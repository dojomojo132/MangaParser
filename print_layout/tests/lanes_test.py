"""Полосы обработки: видеокарта и сборка разных тайтлов идут вместе, один тайтл — по очереди.

    python print_layout/tests/lanes_test.py
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from print_layout import server  # noqa: E402


def reset() -> None:
    with server.PROC_CV:
        server.PROC_WAIT.clear()
        server.PROC_RUN.clear()
        server.JOBS.clear()


def wait_state(job, state="done", timeout=3):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if job.get("state") == state and (state != "done" or job.get("stage") == "done"):
            return True
        time.sleep(0.02)
    return False


def start(kind, resources, scope, fn, **extra):
    jid, job = server.new_job(kind)
    job.update(resources=list(resources), scope=list(scope), nolock=True, **extra)
    server.run_job(job, fn)
    return job


def test_other_title_runs_during_gpu():
    reset()
    gate = threading.Event()
    seen = []

    def gpu():
        seen.append("gpu-start")
        gate.wait(3)
        seen.append("gpu-end")
        return {"ok": True}

    def cpu():
        seen.append("cpu-start")
        return {"ok": True}

    jg = start("upscale", ["gpu"], ["title-a"], gpu)
    t0 = time.time()
    while "gpu-start" not in seen and time.time() - t0 < 2:
        time.sleep(0.02)
    assert "gpu-start" in seen, seen
    jc = start("layout", ["cpu"], ["title-b"], cpu)
    assert wait_state(jc), jc
    assert "cpu-start" in seen and "gpu-end" not in seen, seen
    gate.set()
    assert wait_state(jg), jg
    assert seen.index("cpu-start") < seen.index("gpu-end")


def test_same_title_stays_in_order():
    reset()
    gate = threading.Event()
    seen = []

    def gpu():
        seen.append("gpu-start")
        gate.wait(3)
        seen.append("gpu-end")
        return {"ok": True}

    def cpu():
        seen.append("cpu-start")
        return {"ok": True}

    jg = start("upscale", ["gpu"], ["title-a"], gpu)
    t0 = time.time()
    while "gpu-start" not in seen and time.time() - t0 < 2:
        time.sleep(0.02)
    jc = start("layout", ["cpu"], ["title-a"], cpu)
    time.sleep(0.3)
    assert "cpu-start" not in seen, seen
    gate.set()
    assert wait_state(jg) and wait_state(jc)
    assert seen == ["gpu-start", "gpu-end", "cpu-start"], seen


def test_two_gpu_jobs_do_not_overlap():
    reset()
    order = []
    first = threading.Event()

    def make(label, hold):
        def fn():
            order.append(label + "-start")
            if hold:
                first.wait(3)
            order.append(label + "-end")
            return {"ok": True}
        return fn

    a = start("upscale", ["gpu"], ["title-a"], make("a", True))
    t0 = time.time()
    while "a-start" not in order and time.time() - t0 < 2:
        time.sleep(0.02)
    b = start("process", ["gpu"], ["title-b"], make("b", False))
    time.sleep(0.3)
    assert "b-start" not in order, order
    first.set()
    assert wait_state(a) and wait_state(b)
    assert order.index("a-end") < order.index("b-start"), order


def test_layout_jumps_ahead_of_same_title_wait():
    """Сборка другого тайтла не стоит за сборкой, которую держит свой апскейл."""
    reset()
    gate = threading.Event()
    seen = []

    def gpu():
        seen.append("gpu")
        gate.wait(3)
        return {"ok": True}

    def slow_layout():
        seen.append("layout-a")
        return {"ok": True}

    def other():
        seen.append("layout-b")
        return {"ok": True}

    start("upscale", ["gpu"], ["title-a"], gpu)
    t0 = time.time()
    while "gpu" not in seen and time.time() - t0 < 2:
        time.sleep(0.02)
    ja = start("layout", ["cpu"], ["title-a"], slow_layout)
    jb = start("layout", ["cpu"], ["title-b"], other)
    assert wait_state(jb), jb
    assert "layout-b" in seen and "layout-a" not in seen, seen
    gate.set()
    assert wait_state(ja), ja
    assert seen.index("layout-b") < seen.index("layout-a")


def test_cancel_queued_same_title():
    reset()
    gate = threading.Event()
    ran = []

    def gpu():
        gate.wait(3)
        return {"ok": True}

    def cpu():
        ran.append("no")
        return {"ok": True}

    jg = start("upscale", ["gpu"], ["title-a"], gpu)
    t0 = time.time()
    while jg.get("stage") == "queued" and time.time() - t0 < 2:
        time.sleep(0.02)
    jc = start("layout", ["cpu"], ["title-a"], cpu)
    time.sleep(0.15)
    jc["cancel"] = True
    with server.PROC_CV:
        server.PROC_CV.notify_all()
    assert wait_state(jc), jc
    assert ran == [], ran
    assert "очереди" in (jc.get("result") or {}).get("message", "")
    gate.set()
    assert wait_state(jg)


def test_layout_is_cpu_lane_and_starts_during_gpu():
    """Раскладка другого тайтла не ждёт чужую обработку, даже если страницы ещё не в кеше."""
    reset()
    gate = threading.Event()
    seen = []

    def gpu():
        seen.append("gpu")
        gate.wait(3)
        return {"ok": True}

    def cpu():
        seen.append("cpu")
        return {"ok": True}

    jg = start("process", ["gpu"], ["title-a"], gpu)
    t0 = time.time()
    while "gpu" not in seen and time.time() - t0 < 2:
        time.sleep(0.02)
    _jid, job = server.new_job("layout")
    job.update(nolock=True, names=["sb-not-in-cache"], scope=["title-b"])
    server.run_job(job, cpu)
    assert server._resources_for({"kind": "layout", "names": ["sb-not-in-cache"]}) == ["cpu"]
    assert wait_state(job), job
    assert "cpu" in seen and seen.index("cpu") > seen.index("gpu")
    gate.set()
    assert wait_state(jg), jg


def test_cloud_jobs_overlap_and_keep_a_limit():
    """Пока облачное задание считается, следующее из очереди уже стартует. Третье ждёт свободный слот."""
    reset()
    old = server._cloud_limit
    server._cloud_limit = lambda: 2
    try:
        gates = [threading.Event(), threading.Event(), threading.Event()]
        started = []
        lock = threading.Lock()

        def make(i):
            def fn():
                with lock:
                    started.append(i)
                gates[i].wait(3)
                return {"ok": True}
            return fn

        jobs = []
        for i in range(3):
            _jid, job = server.new_job("process")
            job.update(backend="cloud", nolock=True, names=[f"c{i}"], scope=["title-a"])
            server.run_job(job, make(i))
            jobs.append(job)
        t0 = time.time()
        while len(started) < 2 and time.time() - t0 < 2:
            time.sleep(0.02)
        time.sleep(0.25)
        assert sorted(started) == [0, 1], started
        assert jobs[2].get("stage") == "queued", jobs[2]
        gates[0].set()
        t0 = time.time()
        while 2 not in started and time.time() - t0 < 2:
            time.sleep(0.02)
        assert 2 in started, started
        gates[1].set()
        gates[2].set()
        assert all(wait_state(j) for j in jobs)
        assert server._resources_for({"kind": "process", "backend": "cloud"}) == ["cloud"]
        assert server._resources_for({"kind": "process", "backend": "local"}) == ["gpu"]
        assert server._resources_for({"kind": "process"}) == ["gpu"]
    finally:
        server._cloud_limit = old


def test_cancel_queued_cloud_job():
    reset()
    old = server._cloud_limit
    server._cloud_limit = lambda: 1
    gate = threading.Event()
    ran = []
    try:
        def hold():
            gate.wait(3)
            return {"ok": True}

        def nxt():
            ran.append("ran")
            return {"ok": True}

        _jid, first = server.new_job("process")
        first.update(backend="cloud", nolock=True, names=["c0"], scope=["title-a"])
        server.run_job(first, hold)
        t0 = time.time()
        while first.get("stage") == "queued" and time.time() - t0 < 2:
            time.sleep(0.02)
        _jid, second = server.new_job("process")
        second.update(backend="cloud", nolock=True, names=["c1"], scope=["title-a"])
        server.run_job(second, nxt)
        time.sleep(0.15)
        second["cancel"] = True
        with server.PROC_CV:
            server.PROC_CV.notify_all()
        assert wait_state(second), second
        assert ran == [], ran
        assert "очереди" in (second.get("result") or {}).get("message", "")
        gate.set()
        assert wait_state(first), first
    finally:
        server._cloud_limit = old


def test_uncached_layout_waits_for_gpu():
    reset()
    gate = threading.Event()
    seen = []

    def gpu():
        seen.append("gpu")
        gate.wait(3)
        return {"ok": True}

    def both():
        seen.append("both")
        return {"ok": True}

    jg = start("upscale", ["gpu"], ["title-a"], gpu)
    t0 = time.time()
    while "gpu" not in seen and time.time() - t0 < 2:
        time.sleep(0.02)
    jb = start("layout", ["cpu", "gpu"], ["title-b"], both)
    time.sleep(0.3)
    assert "both" not in seen, seen
    gate.set()
    assert wait_state(jg) and wait_state(jb)
    assert seen == ["gpu", "both"], seen


def main() -> int:
    tests = [
        test_other_title_runs_during_gpu,
        test_same_title_stays_in_order,
        test_two_gpu_jobs_do_not_overlap,
        test_layout_jumps_ahead_of_same_title_wait,
        test_cancel_queued_same_title,
        test_layout_is_cpu_lane_and_starts_during_gpu,
        test_cloud_jobs_overlap_and_keep_a_limit,
        test_cancel_queued_cloud_job,
        test_uncached_layout_waits_for_gpu,
    ]
    failed = 0
    for t in tests:
        reset()
        try:
            t()
            print("ok", t.__name__)
        except Exception as e:  # noqa: BLE001
            failed += 1
            print("FAIL", t.__name__, type(e).__name__, e)
        finally:
            reset()
    print("failed", failed)
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
