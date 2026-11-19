"""Домашняя обработка пачкой: один ncnn на несколько страниц, доводка на процессоре параллельно.

Пока видеокарта считает страницу N+1, процессор дописывает страницу N (кривая, кеш).
Готовая страница сразу попадает в кеш, поэтому пауза, стоп и повторный запуск продолжают с места.
Облачный конвейер сюда не заходит.
"""
from __future__ import annotations

import queue
import threading
import time
from pathlib import Path


class PipeStopped(RuntimeError):
    """Остановка. records — уже записанные страницы, done — сколько исходников готово из total."""

    def __init__(self, records, done: int, total: int):
        super().__init__("отменено")
        self.records = [dict(r) for r in (records or [])]
        self.done = int(done or 0)
        self.total = int(total or 0)


def stopped_summary(records, done: int, total: int, *, seconds=None, from_scratch: bool = False) -> dict:
    """Итог задания после стопа. Это не ошибка: готовое остаётся, остальное — по «Продолжить»."""
    items = [dict(r) for r in (records or [])]
    hits = sum(1 for r in items if (r.get("cache") or {}).get("index") == "hit")
    done_n = int(done or 0)
    total_n = int(total or 0)
    out = {
        "ok": True,
        "stopped": True,
        "pages": done_n,
        "total": total_n,
        "from_cache": hits,
        "computed": len(items) - hits,
        "items": items,
        "from_scratch": bool(from_scratch),
        "message": f"остановлено: готово {done_n} из {total_n}, остальное — по «Продолжить»",
    }
    if seconds is not None:
        out["seconds"] = seconds
    return out


def _is_stop(err: BaseException) -> bool:
    return isinstance(err, PipeStopped) or (isinstance(err, RuntimeError) and "отменено" in str(err))


class RunControl:
    """Пауза между пачками и остановка. Проверка дешёвая, будить — wake()."""

    def __init__(self, cancelled=None, paused=None):
        self._cancelled = cancelled or (lambda: False)
        self._paused = paused or (lambda: False)
        self.cv = threading.Condition()

    def cancelled(self) -> bool:
        try:
            return bool(self._cancelled())
        except Exception:
            return False

    def paused(self) -> bool:
        try:
            return bool(self._paused())
        except Exception:
            return False

    def checkpoint(self) -> None:
        while True:
            if self.cancelled():
                raise RuntimeError("отменено")
            if not self.paused():
                return
            with self.cv:
                self.cv.wait(0.25)

    def wake(self) -> None:
        with self.cv:
            self.cv.notify_all()


class StageBoard:
    """Счётчики полос: страница N из M, ждёт / идёт / готово, оценка остатка."""

    def __init__(self, stages: list[dict], total: int, publish=None):
        self.ids = [s["id"] for s in stages]
        self.rows = [{
            "id": s["id"], "label": s["label"], "done": 0, "total": total,
            "state": "wait", "eta_s": None, "t0": None,
        } for s in stages]
        self._i = {s["id"]: n for n, s in enumerate(self.rows)}
        self.need: dict = {}
        self.got: dict = {}
        self.closed: dict = {}
        self.lock = threading.Lock()
        self.publish = publish
        self._emit()

    def _row(self, sid):
        n = self._i.get(sid)
        return None if n is None else self.rows[n]

    def snapshot(self) -> list[dict]:
        with self.lock:
            return [{k: r[k] for k in ("id", "label", "done", "total", "state", "eta_s")} for r in self.rows]

    def _emit(self) -> None:
        fn = self.publish
        if not fn:
            return
        rows = [{k: r[k] for k in ("id", "label", "done", "total", "state", "eta_s")} for r in self.rows]
        try:
            fn(rows)
        except Exception:
            pass

    def begin(self, sid: str) -> None:
        with self.lock:
            row = self._row(sid)
            if not row or row["state"] == "done":
                return
            if row["t0"] is None:
                row["t0"] = time.perf_counter()
            if row["state"] == "wait":
                row["state"] = "run"
            self._emit()

    def expect(self, src_i: int, sid: str, n: int) -> None:
        with self.lock:
            self.need[(src_i, sid)] = max(1, int(n))
            self.got.setdefault((src_i, sid), 0)

    def mark(self, src_i: int, sid: str) -> None:
        with self.lock:
            key = (src_i, sid)
            if self.closed.get(key) or sid not in self._i:
                return
            self.need.setdefault(key, 1)
            self.got[key] = self.got.get(key, 0) + 1
            if self.got[key] < self.need[key]:
                self._touch(sid)
                self._emit()
                return
            self.closed[key] = True
            self._bump(sid)
            self._emit()

    def complete_all(self, src_i: int) -> None:
        with self.lock:
            for sid in self.ids:
                key = (src_i, sid)
                if self.closed.get(key):
                    continue
                self.closed[key] = True
                self._bump(sid)
            self._emit()

    def _touch(self, sid: str) -> None:
        row = self._row(sid)
        if not row or row["state"] == "done":
            return
        if row["t0"] is None:
            row["t0"] = time.perf_counter()
        if row["state"] == "wait":
            row["state"] = "run"

    def _bump(self, sid: str) -> None:
        row = self._row(sid)
        if not row:
            return
        if row["t0"] is None:
            row["t0"] = time.perf_counter()
        row["done"] = min(row["total"], row["done"] + 1)
        if row["done"] >= row["total"]:
            row["state"] = "done"
            row["eta_s"] = 0
            return
        row["state"] = "run"
        elapsed = time.perf_counter() - row["t0"]
        if row["done"] >= 1 and elapsed >= 0.05:
            row["eta_s"] = int(round((row["total"] - row["done"]) * elapsed / row["done"]))
        else:
            row["eta_s"] = None


def _batch_key(job: dict) -> tuple:
    cfg = job["up_cfg"]
    return (str(cfg.get("model")), int(cfg.get("scale") or 0), int(job.get("tile") or 0),
            str(cfg.get("exe")), str(cfg.get("models")))


def _cached_records(got: list, src: Path, page_key: str, chapter: str, preset_name: str) -> list:
    out = []
    for r in got:
        r = dict(r)
        c0 = dict(r.get("cache") or {})
        r.update(src=str(src), page_key=page_key, chapter=chapter, preset=preset_name,
                 cache={"upscale": "skip" if c0.get("upscale") == "skip" else "hit", "final": "hit", "index": "hit"},
                 timings={})
        out.append(r)
    return out


def process_local(files, *, chapter: str, preset: str | None, from_scratch: bool, log, live_config,
                  progress, cancelled, skip_legacy: bool, stage: str, cache, cfg: dict,
                  control: RunControl | None = None, batch_runner=None) -> list:
    """Локальный конвейер. Пиксели те же, что у process_source: общие prepare/plan/finish."""
    from . import pipeline as P

    files = [Path(p) for p in files]
    if not files:
        return []
    control = control or RunControl(cancelled, None)
    if batch_runner is None:
        def batch_runner(inputs, up_cfg, tile, on_ready, is_cancelled):
            return P.run_engine_batch(inputs, up_cfg, tile, on_ready=on_ready, cancelled=is_cancelled, log=say)

    log_lock = threading.Lock()

    def say(msg: str) -> None:
        if not log:
            return
        with log_lock:
            log(msg)

    def publish_stages(rows):
        fn = getattr(progress, "stages", None) if progress else None
        if fn:
            try:
                fn(rows)
            except Exception:
                pass

    found = []
    seen = set()
    for src in files:
        name = P.page_preset_for(src, chapter, preset, cache)
        if not name:
            continue
        try:
            pr = P.get_preset(cfg, name)
        except KeyError:
            continue
        for st in P.enabled_stages(pr, cfg):
            if st["id"] not in seen:
                seen.add(st["id"])
                found.append(st)
    order = {sid: i for i, sid in enumerate(P.PAGE_STEPS)}
    found.sort(key=lambda s: order.get(s["id"], 99))
    for i, st in enumerate(found, 1):
        st["label"] = f"{i}. {st['name']}"
    board = StageBoard(found, len(files), publish_stages)

    gpu_q: queue.Queue = queue.Queue()
    post_q: queue.Queue = queue.Queue()
    slots: dict = {}
    err: list = []
    done_n = [0]
    state_lock = threading.Lock()

    def publish_done() -> None:
        if not progress:
            return
        try:
            progress(stage, done_n[0], len(files))
        except Exception:
            pass

    def finish_source(i: int, records: list, preset_name: str, src_hash: str, steps_fp: str, ikey: str,
                      owned_name: str | None, owned_src: str | None = None) -> None:
        try:
            cache.write_index(ikey, records, src_hash=src_hash, steps_fp=steps_fp, preset=preset_name)
        except Exception as e:
            say(f"  индекс обработки не записан: {e}")
        if owned_name:
            P.release_claim(cache, chapter, owned_name, src=Path(owned_src) if owned_src else None)
        slots[i] = records
        with state_lock:
            done_n[0] += 1
            n_done = done_n[0]
        publish_done()
        return n_done

    def post_loop() -> None:
        acc: dict = {}
        try:
            while True:
                item = post_q.get()
                if item is None:
                    return
                kind = item.get("kind")
                if kind == "cached":
                    board.complete_all(item["i"])
                    slots[item["i"]] = item["records"]
                    if item.get("owned"):
                        owned_src = item.get("owned_src")
                        P.release_claim(cache, chapter, item["owned"], src=Path(owned_src) if owned_src else None)
                    with state_lock:
                        done_n[0] += 1
                    publish_done()
                    continue
                if kind == "skip":
                    board.complete_all(item["i"])
                    with state_lock:
                        done_n[0] += 1
                    publish_done()
                    continue
                board.begin("curve_b")
                if "finish" in board.ids:
                    board.begin("finish")
                rec = P.finish_after_upscale(
                    item["rec"], item["im"], item["cur_hash"], need_up=item["need_up"],
                    up_hash=item["up_hash"], preset=item["preset"], cache=cache,
                    from_scratch=from_scratch, chapter=chapter, preset_name=item["preset_name"],
                )
                board.mark(item["i"], "curve_b")
                board.mark(item["i"], "finish")
                bag = acc.setdefault(item["i"], {"recs": [None] * item["n"], "owned": None, "owned_src": None})
                if item.get("owned"):
                    bag["owned"] = item["owned"]
                    bag["owned_src"] = item.get("owned_src")
                bag["recs"][item["hi"]] = rec
                if all(r is not None for r in bag["recs"]):
                    finish_source(
                        item["i"], bag["recs"], item["preset_name"], item["src_hash"],
                        item["steps_fp"], item["ikey"], bag.get("owned"), bag.get("owned_src"),
                    )
        except Exception as e:
            err.append(e)

    def run_batch(buf: list) -> None:
        if not buf:
            return
        try:
            control.checkpoint()
            board.begin("upscale")
            up_cfg = buf[0]["up_cfg"]
            tile = buf[0]["tile"]
            inputs = [b["in_png"] for b in buf]
            say(f"  upscale пачка {len(inputs)} ×{up_cfg.get('scale')} {up_cfg.get('model')}")

            def on_ready(i, im):
                if i < 0 or i >= len(buf) or "im" in buf[i]:
                    return
                job = buf[i]
                if im.mode != "L":
                    im = P.to_L(im)
                cache.write_blob("upscale", job["up_hash"], im, overwrite=from_scratch)
                job["rec"]["cache"]["upscale"] = "miss"
                job["rec"].setdefault("stage_hash", {})["upscale"] = job["up_hash"]
                job["rec"]["upscale_path"] = str(cache.blob_path("upscale", job["up_hash"]))
                job["rec"]["upscale_size"] = list(im.size)
                job["im"] = im
                board.mark(job["i"], "upscale")
                payload = {k: job[k] for k in job if k not in ("im", "kind")}
                payload["kind"] = "half"
                payload["im"] = im
                post_q.put(payload)

            batch_runner(inputs, up_cfg, tile, on_ready, control.cancelled)
            missing = [b["rec"]["page_id"] for b in buf if "im" not in b]
            if missing and not control.cancelled():
                raise RuntimeError("апскейл не вернул: " + ", ".join(missing[:5]))
        finally:
            for b in buf:
                P._unlink_quietly(b.get("in_png"))

    def gpu_loop() -> None:
        buf: list = []
        try:
            while True:
                item = gpu_q.get()
                if item is None:
                    if buf:
                        run_batch(buf)
                        buf = []
                    break
                if item.get("kind") != "gpu":
                    post_q.put(item)
                    continue
                if buf and _batch_key(buf[0]) != _batch_key(item):
                    run_batch(buf)
                    buf = []
                buf.append(item)
                if len(buf) >= int(buf[0].get("chunk") or 8):
                    run_batch(buf)
                    buf = []
        except Exception as e:
            err.append(e)
        finally:
            post_q.put(None)

    def prep_loop() -> None:
        try:
            if any(s["id"] == "descreen" for s in found):
                board.begin("descreen")
            for i, src in enumerate(files):
                control.checkpoint()
                src = Path(src)
                pk = P.page_key_of(chapter, src.name, src)
                name = P.page_preset_for(src, chapter, preset, cache)
                if not name:
                    if skip_legacy:
                        gpu_q.put({"kind": "skip", "i": i})
                        continue
                    raise ValueError("пресет не выбран (режим «как сейчас» пайплайн не гоняет)")
                page_preset = P.get_preset(cfg, name)
                owned = P.try_claim(cache, chapter, src.name, src=src)
                if not owned and from_scratch:
                    say(f"  {src.name}: уже считает другая машина, с нуля здесь не дублирую")
                    gpu_q.put({"kind": "skip", "i": i})
                    continue
                if not owned:
                    P.wait_foreign_claim(cache, chapter, src.name, log=say, cancelled=control.cancelled, src=src)
                    owned = P.try_claim(cache, chapter, src.name, src=src)
                if not owned:
                    say(f"  {src.name}: захват всё ещё у другой машины — пропускаю")
                    gpu_q.put({"kind": "skip", "i": i})
                    continue
                handed = False
                try:
                    split_spreads = bool(page_preset.get("split_spreads", True))
                    src_hash = P.src_sha1(cache, src)
                    steps_fp = P.page_steps_fp(page_preset, cfg, split_spreads)
                    ikey = P.index_key(src_hash, steps_fp)
                    if not from_scratch:
                        got = cache.read_index(ikey)
                        if got:
                            say(f"  {src.name}: из кеша обработки ({len(got)} стр.)")
                            gpu_q.put({"kind": "cached", "i": i, "owned": src.name, "owned_src": str(src),
                                       "records": _cached_records(got, src, pk, chapter, name)})
                            handed = True
                            continue
                    from PIL import Image
                    im = P.flatten_rgb(Image.open(src))
                    im.load()
                    w, h = im.size
                    halves, ds_meta = P.prepare_halves(
                        im, src_hash, page_preset, split_spreads, say=say, src_name=src.name,
                    )
                    for _side, him, h_in in halves:
                        cache.write_blob("descreen", h_in, him, overwrite=from_scratch)
                    mine = {s["id"] for s in P.enabled_stages(page_preset, cfg)}
                    for sid in board.ids:
                        if sid not in mine or sid == "descreen":
                            board.expect(i, sid, 1)
                            board.mark(i, sid)
                        else:
                            board.expect(i, sid, len(halves))
                    work = cache.root / "tmp" / chapter
                    work.mkdir(parents=True, exist_ok=True)
                    for hi, (side, him, h_in) in enumerate(halves):
                        page_id = src.stem + (f"_{side}" if side else "")
                        plan = P.plan_upscale(him, h_in, page_preset, cfg)
                        rec = {
                            "src": str(src), "src_hash": src_hash, "page_key": pk, "page_id": page_id,
                            "chapter": chapter, "preset": name, "side": side or None, "src_size": [w, h],
                            "in_size": list(him.size), "descreen": ds_meta, "cache": {}, "timings": {},
                            "stage_hash": {"descreen": h_in},
                            "sheet_dpi": plan["sheet_dpi"], "min_dpi": plan["min_dpi"],
                            "need_upscale": plan["need_up"], "tile": plan["tile"],
                        }
                        common = {
                            "i": i, "hi": hi, "n": len(halves), "rec": rec, "cur_hash": h_in,
                            "need_up": plan["need_up"], "up_hash": plan["up_hash"], "preset": page_preset,
                            "preset_name": name, "src_hash": src_hash, "steps_fp": steps_fp, "ikey": ikey,
                            "owned": src.name if hi == 0 else None,
                            "owned_src": str(src) if hi == 0 else None,
                        }
                        if not plan["need_up"]:
                            rec["cache"]["upscale"] = "skip"
                            rec["stage_hash"]["upscale"] = "skip"
                            rec["upscale_size"] = list(him.size)
                            board.mark(i, "upscale")
                            post_q.put({"kind": "half", "im": him, **common})
                            continue
                        blob = cache.blob_path("upscale", plan["up_hash"])
                        if (not from_scratch) and blob.is_file():
                            cached = Image.open(blob)
                            cached.load()
                            rec["cache"]["upscale"] = "hit"
                            rec["stage_hash"]["upscale"] = plan["up_hash"]
                            rec["upscale_path"] = str(blob)
                            rec["upscale_size"] = list(cached.size)
                            say(f"  upscale {page_id} CACHE HIT {cached.size}")
                            board.mark(i, "upscale")
                            post_q.put({"kind": "half", "im": cached, **common})
                            continue
                        in_png = work / f"{i:04d}_{hi:02d}_{page_id}_in.png"
                        P._save_temp_png(him if him.mode in ("RGB", "L") else P.flatten_rgb(him), in_png)
                        gpu_q.put({
                            "kind": "gpu", "in_png": in_png, "up_cfg": plan["up_cfg"], "tile": plan["tile"],
                            "chunk": plan["chunk"], **common,
                        })
                    handed = True
                finally:
                    if owned and not handed:
                        P.release_claim(cache, chapter, src.name, src=src)
        except Exception as e:
            err.append(e)
        finally:
            gpu_q.put(None)

    if progress:
        try:
            progress(stage, 0, len(files))
        except Exception:
            pass
    prep = threading.Thread(target=prep_loop, name="pipe-prep", daemon=True)
    gpu = threading.Thread(target=gpu_loop, name="pipe-gpu", daemon=True)
    post = threading.Thread(target=post_loop, name="pipe-post", daemon=True)
    prep.start()
    gpu.start()
    post.start()
    prep.join()
    gpu.join()
    post.join()
    if err:
        if all(_is_stop(e) for e in err):
            out = []
            for i in range(len(files)):
                out.extend(slots.get(i) or [])
            with state_lock:
                ready = done_n[0]
            raise PipeStopped(out, ready, len(files))
        raise err[0]
    out = []
    for i in range(len(files)):
        out.extend(slots.get(i) or [])
    return out
