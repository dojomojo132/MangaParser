"""Клиент облачного конвейера manga-pipeline-api (HTTP, без Modal SDK).

GPU сервиса делает descreen → 4× → кривую. Панель забирает итоги (PNG L)
в тот же кеш, что и локальный process_source, пока остальные страницы ещё
считаются. PDF облака панель не качает и просит сервис его не собирать
(skip_assemble): печатный PDF по-прежнему делает локальная раскладка.

Токен читается из MANGA_PIPELINE_TOKEN или из файла в профиле пользователя
(%USERPROFILE%\\.manga_pipeline_token). В логи и исключения не попадает.
URL читается из MANGA_PIPELINE_URL или из файла в профиле пользователя
(%USERPROFILE%\\.manga_pipeline_url).
"""
from __future__ import annotations

import io
import json
import os
import re
import threading
import time
import uuid
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

from PIL import Image

from . import pipeline

Image.MAX_IMAGE_PIXELS = None

DEFAULT_BASE = ""
MAX_UPLOAD = 80 * 1024 * 1024
# Сервис поднимает до 8 GPU. Одна глава их занимает. Два задания сразу прячут холодный
# старт: следующее создаётся и грузится, пока текущее ещё считается. Больше двух
# делит те же 8 контейнеров и не ускоряет очередь.
CLOUD_PARALLEL_DEFAULT = 2
CLOUD_PARALLEL_MAX = 8
ALLOWED_SUFFIX = {".png", ".jpg", ".jpeg", ".webp", ".avif", ".bmp", ".tif", ".tiff"}
LOCAL_HINT = "Можно переключить «Где обрабатывать» на «дома» и посчитать на этом ПК."
_SOURCE_META = {
    "site", "url", "title", "folder", "pages", "downloaded_at", "series", "volume",
    "chapter", "kind", "source_id", "reading", "page_urls",
}


class CloudPipelineError(RuntimeError):
    """Облако не смогло посчитать страницы. Панель не падает: сообщение и предложение локального пути."""

    def __init__(self, message: str, *, offer_local: bool = True):
        super().__init__(message)
        self.offer_local = offer_local


def cloud_fail(message: str) -> CloudPipelineError:
    text = (message or "облачная обработка не удалась").strip()
    if "дома" not in text:
        text = text + " " + LOCAL_HINT
    return CloudPipelineError(text, offer_local=True)


def redact(text: str, token: str | None = None) -> str:
    """Убрать токен и заголовок Bearer из текста, который может уйти в лог или в ответ панели."""
    if not text:
        return ""
    out = str(text)
    if token and token in out:
        out = out.replace(token, "***")
    out = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~+/=-]{6,}", r"\1***", out)
    out = re.sub(r"(?i)(MANGA_PIPELINE_TOKEN\s*[=:]\s*)\S+", r"\1***", out)
    return out


def token_paths() -> list[Path]:
    """Кандидаты файла токена вне репозитория. Каталог можно переопределить MANGA_PIPELINE_TOKEN_FILE."""
    found: list[Path] = []
    explicit = (os.environ.get("MANGA_PIPELINE_TOKEN_FILE") or "").strip()
    if explicit:
        found.append(Path(explicit))
    home = (os.environ.get("USERPROFILE") or os.environ.get("HOME") or "").strip()
    if not home:
        home = str(Path.home())
    found.append(Path(home) / ".manga_pipeline_token")
    uniq: list[Path] = []
    seen = set()
    for p in found:
        key = str(p)
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def cloud_parallel(cfg: dict | None = None) -> int:
    """Сколько облачных заданий обработки держать одновременно. Настройку backend не меняет."""
    raw = None
    if cfg is not None:
        raw = (cfg.get("pipeline") or {}).get("cloud_parallel")
    else:
        try:
            raw = (pipeline._read_full_config().get("pipeline") or {}).get("cloud_parallel")
        except Exception:  # noqa: BLE001
            raw = None
    try:
        n = CLOUD_PARALLEL_DEFAULT if raw is None else int(raw)
    except (TypeError, ValueError):
        n = CLOUD_PARALLEL_DEFAULT
    return max(1, min(CLOUD_PARALLEL_MAX, n))


def run_cloud_chapters(count: int, limit: int, run_one, cancelled=None) -> list:
    """Запускает run_one(i) для i=0..count-1, не больше limit одновременно.

    Следующая глава уходит в облако, пока предыдущие ещё считаются. Отмена не стартует
    оставшиеся. Первая ошибка останавливает новые старты и пробрасывается, когда
    уже начатые вызовы вернулись.
    """
    count = int(count)
    if count <= 0:
        return []
    limit = max(1, min(int(limit), count))
    slots: list = [None] * count
    nxt = {"i": 0}
    error: list = []
    lock = threading.Lock()

    def worker() -> None:
        while True:
            if (cancelled and cancelled()) or error:
                return
            with lock:
                if error or (cancelled and cancelled()):
                    return
                i = nxt["i"]
                if i >= count:
                    return
                nxt["i"] = i + 1
            try:
                slots[i] = run_one(i)
            except Exception as exc:  # noqa: BLE001 — наружу уходит первая
                with lock:
                    if not error:
                        error.append(exc)
                return

    threads = [threading.Thread(target=worker, daemon=True) for _ in range(limit)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    if error:
        raise error[0]
    if cancelled and cancelled() and any(slot is None for slot in slots):
        raise RuntimeError("отменено")
    return slots


def load_token() -> str:
    """Токен HTTP. Пустая строка — не задан. Значение никуда не печатается."""
    env = (os.environ.get("MANGA_PIPELINE_TOKEN") or "").strip()
    if env:
        return env
    for path in token_paths():
        try:
            if not path.is_file():
                continue
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    return line
        except OSError:
            continue
    return ""


def url_paths() -> list[Path]:
    """Кандидаты файла URL вне репозитория. Можно переопределить MANGA_PIPELINE_URL_FILE."""
    found: list[Path] = []
    explicit = (os.environ.get("MANGA_PIPELINE_URL_FILE") or "").strip()
    if explicit:
        found.append(Path(explicit))
    home = (os.environ.get("USERPROFILE") or os.environ.get("HOME") or "").strip()
    if not home:
        home = str(Path.home())
    found.append(Path(home) / ".manga_pipeline_url")
    uniq: list[Path] = []
    seen = set()
    for p in found:
        key = str(p)
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def base_url() -> str:
    """Базовый URL облака. Пустая строка — не задан."""
    env = (os.environ.get("MANGA_PIPELINE_URL") or "").strip()
    if env:
        return env.rstrip("/")
    for path in url_paths():
        try:
            if not path.is_file():
                continue
            for line in path.read_text(encoding="utf-8-sig").splitlines():
                line = line.strip()
                if line and not line.startswith("#"):
                    return line.rstrip("/")
        except OSError:
            continue
    return (DEFAULT_BASE or "").rstrip("/")



def token_configured() -> bool:
    return bool(load_token())


def preset_to_cloud(name: str, cfg: dict) -> tuple[str, dict | None]:
    """Встроенный id уходит как есть. Свой пресет из config — samsung-laser + overrides шагов."""
    if name in pipeline.BUILTIN_IDS:
        return name, None
    preset = pipeline.get_preset(cfg, name)
    overrides: dict = {"split_spreads": bool(preset.get("split_spreads", True))}
    for step in preset.get("steps") or []:
        sid = step.get("id")
        if not sid:
            continue
        params = {}
        for key, value in (step.get("params") or {}).items():
            if key in ("exe", "models"):
                continue  # пути ncnn на этом ПК; в облаке свой torch
            if value is None or value == "":
                continue
            params[key] = value
        overrides[sid] = {"on": bool(step.get("on")), **params}
    return "samsung-laser", overrides


def cloud_filename(name: str) -> str:
    """Имя файла так же, как safe_name на сервисе: суффикс из списка, без каталога."""
    base = Path(str(name).split("?", 1)[0].split("#", 1)[0]).name or "page.png"
    if base in {".", ".."}:
        base = "page.png"
    if Path(base).suffix.lower() not in ALLOWED_SUFFIX:
        stem = Path(base).stem or "page"
        base = stem + ".png"
    return base


def _urls_of(value) -> list[str]:
    if isinstance(value, str):
        raw = [value]
    elif isinstance(value, dict):
        raw = []
        if isinstance(value.get("url"), str):
            raw.append(value["url"])
        for item in value.get("fallback_urls") or []:
            if isinstance(item, str):
                raw.append(item)
    elif isinstance(value, list):
        raw = [item for item in value if isinstance(item, str)]
    else:
        return []
    return [u for u in raw if u.lower().startswith(("http://", "https://"))]


def _accept(idx: dict, key, value) -> None:
    urls = _urls_of(value)
    if key and urls and str(key) not in idx:
        idx[str(key)] = urls


def _absorb_url_obj(idx: dict, obj) -> None:
    if isinstance(obj, list):
        for item in obj:
            if isinstance(item, dict):
                _accept(idx, item.get("file") or item.get("name"), item)
                if item.get("index") not in (None, ""):
                    try:
                        _accept(idx, f"{int(item['index']):03d}", item)
                    except (TypeError, ValueError):
                        pass
        return
    if not isinstance(obj, dict):
        return
    if isinstance(obj.get("page_urls"), (dict, list)):
        _absorb_url_obj(idx, obj["page_urls"])
    pages = obj.get("pages")
    if isinstance(pages, list):
        _absorb_url_obj(idx, pages)
    for key, value in obj.items():
        if key in _SOURCE_META:
            continue
        _accept(idx, key, value)


def _read_json(path: Path):
    try:
        if path.is_file():
            return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return None


def load_url_index(folder: Path) -> dict:
    """Имя или номер страницы → список http(s) URL. Пусто, если парсер ссылки не сохранил."""
    idx: dict = {}
    _absorb_url_obj(idx, _read_json(Path(folder) / ".source.json"))
    _absorb_url_obj(idx, _read_json(Path(folder) / ".page_urls.json"))
    return idx


def urls_for_page(src: Path, memo: dict | None = None) -> list[str]:
    folder = Path(src).parent
    key = str(folder)
    if memo is not None and key in memo:
        idx = memo[key]
    else:
        idx = load_url_index(folder)
        if memo is not None:
            memo[key] = idx
    name = Path(src).name
    if name in idx:
        return list(idx[name])
    hits = [v for k, v in idx.items() if Path(str(k)).stem == Path(name).stem]
    if len(hits) == 1:
        return list(hits[0])
    return []


def default_http(method: str, url: str, headers: dict | None, data: bytes | None, timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read()
        except OSError:
            body = b""
        return int(exc.code), body


def _encode_multipart(fields: dict, files: list[tuple[str, str, bytes]]) -> tuple[bytes, str]:
    boundary = "----mangaparser" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for key, value in fields.items():
        chunks.append(
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{key}\"\r\n\r\n{value}\r\n".encode("utf-8")
        )
    for field, filename, payload in files:
        safe = filename.replace('"', "")
        head = (
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"{field}\"; filename=\"{safe}\"\r\n"
            "Content-Type: application/octet-stream\r\n\r\n"
        )
        chunks.append(head.encode("utf-8"))
        chunks.append(payload)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), boundary


def _detail(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    try:
        obj = json.loads(text)
    except ValueError:
        return text[:400]
    detail = obj.get("detail") if isinstance(obj, dict) else None
    if isinstance(detail, list):
        detail = "; ".join(str(x) for x in detail[:4])
    if detail:
        return str(detail)[:400]
    if isinstance(obj, dict) and obj.get("error"):
        return str(obj.get("error"))[:400]
    return text[:400]


class CloudClient:
    def __init__(self, *, base: str, token: str, http: Callable, log=None, sleep=None, timeout: float = 3 * 3600):
        self.base = base.rstrip("/")
        self.token = token
        self.http = http
        self.log = log
        self.sleep = sleep or time.sleep
        self.timeout = timeout

    def say(self, message: str) -> None:
        if self.log:
            self.log(redact(message, self.token))

    def _request(self, method: str, path: str, *, data: bytes | None = None, headers: dict | None = None,
                 timeout: float = 120, auth: bool = True) -> tuple[int, bytes]:
        hdr = {"User-Agent": "mangaparser-panel", "Accept": "*/*"}
        if auth:
            hdr["Authorization"] = "Bearer " + self.token
        if headers:
            hdr.update(headers)
        try:
            return self.http(method, self.base + path, hdr, data, timeout)
        except CloudPipelineError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = redact(getattr(exc, "reason", None) or exc, self.token)
            raise cloud_fail(f"Облако manga-pipeline-api не ответило ({reason}).") from None

    def _json(self, status: int, raw: bytes, ok: tuple[int, ...]) -> dict:
        if status not in ok:
            detail = redact(_detail(raw), self.token)
            if status == 401:
                raise cloud_fail("Облако не приняло токен (401). Проверьте MANGA_PIPELINE_TOKEN или файл в профиле пользователя.")
            if status == 413:
                raise cloud_fail("Облако отказало: файл больше 80 МиБ или архив слишком большой.")
            raise cloud_fail(f"Облако ответило {status}" + (f": {detail}" if detail else "") + ".")
        if not raw:
            return {}
        try:
            obj = json.loads(raw.decode("utf-8"))
        except ValueError as exc:
            raise cloud_fail("Облако вернуло не JSON.") from exc
        return obj if isinstance(obj, dict) else {}

    def health(self) -> dict:
        status, raw = self._request("GET", "/health", timeout=180, auth=False)
        return self._json(status, raw, (200,))

    def create_job(self, *, preset: str, overrides: dict | None, title: str,
                   files: list[tuple[str, bytes]] | None = None, urls: list[str] | None = None) -> dict:
        files = files or []
        urls = urls or []
        if not files and not urls:
            raise cloud_fail("Нет страниц для облака.")
        payload_size = sum(len(b) for _n, b in files)
        timeout = min(1800, max(120, 60 + payload_size // (256 * 1024)))
        if files:
            fields = {"preset": preset, "title": title, "skip_assemble": "true"}
            if overrides:
                fields["overrides"] = json.dumps(overrides, ensure_ascii=False)
            if urls:
                fields["urls"] = json.dumps(urls, ensure_ascii=False)
            body, boundary = _encode_multipart(fields, [("files", name, data) for name, data in files])
            status, raw = self._request(
                "POST", "/v1/jobs", data=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
                timeout=timeout,
            )
        else:
            obj = {"preset": preset, "title": title, "urls": urls, "skip_assemble": True}
            if overrides:
                obj["overrides"] = overrides
            data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            status, raw = self._request(
                "POST", "/v1/jobs", data=data,
                headers={"Content-Type": "application/json; charset=utf-8"},
                timeout=timeout,
            )
        created = self._json(status, raw, (200, 202))
        if not created.get("job_id"):
            raise cloud_fail("Облако не вернуло номер задачи.")
        return created

    def job(self, job_id: str) -> dict:
        status, raw = self._request("GET", f"/v1/jobs/{job_id}", timeout=60)
        return self._json(status, raw, (200,))

    def get_bytes(self, path: str, *, timeout: float = 300) -> bytes | None:
        status, raw = self._request("GET", path, timeout=timeout)
        if status == 404:
            return None
        if status != 200:
            detail = redact(_detail(raw), self.token)
            raise cloud_fail(f"Не удалось скачать результат облака ({status}" + (f": {detail}" if detail else "") + ").")
        return raw

    def wait(self, job_id: str, *, progress=None, cancelled=None, total: int = 0) -> dict:
        delay = 2.0
        started = time.time()
        last = ""
        while True:
            if cancelled and cancelled():
                raise RuntimeError("отменено")
            snap = self.job(job_id)
            status = str(snap.get("status") or "")
            done = int(snap.get("sources_done") or 0)
            whole = int(snap.get("total") or snap.get("expected_min") or total or 0)
            if progress:
                try:
                    progress(done, whole or total or 1)
                except Exception:
                    pass
            if status != last:
                self.say(f"  облако {job_id[:8]}: {status or '…'}" + (f", готово исходников {done}/{whole}" if whole else ""))
                last = status
            if status == "done":
                return snap
            finals = int(snap.get("finals_ready") or 0)
            if status == "failed":
                if finals > 0:
                    self.say("  облако не собрало PDF, итоги страниц скачиваю — раскладку сделает панель")
                    return snap
                return snap
            if time.time() - started > self.timeout:
                mins = max(1, int(self.timeout // 60))
                raise cloud_fail(
                    f"Облако не успело закончить за {mins} мин (после простоя контейнер стартует несколько минут)."
                )
            self.sleep(delay)
            delay = min(8.0, delay + 1.0)

    def _fetch_verified(self, job_id: str, stem: str) -> list[tuple[str, bytes]]:
        last = "нет ответа"
        for attempt in range(1, 4):
            try:
                halves = _download_halves(self, job_id, stem)
            except CloudPipelineError as exc:
                last = str(exc)
                halves = []
            if halves and all(png_intact(blob) for _side, blob in halves):
                return halves
            last = last or "файл битый или не PNG L"
            self.say(f"  {stem}: итог не целый ({last}), повтор {attempt}/3")
            self.sleep(min(4.0, attempt))
        raise cloud_fail(f"Облако не отдало целый PNG L для {stem} ({last}).")

    def collect_finals(self, job_id: str, stems: list[str], *, progress=None, cancelled=None) -> dict[str, list]:
        """Качает готовые finals пулом, не дожидаясь PDF. Повтор — только битый файл."""
        stems = list(dict.fromkeys(stems))
        got: dict[str, list] = {}
        inflight: dict[str, object] = {}
        started = time.time()
        pool = ThreadPoolExecutor(max_workers=8)
        try:
            while len(got) < len(stems):
                if cancelled and cancelled():
                    raise RuntimeError("отменено")
                if time.time() - started > self.timeout:
                    mins = max(1, int(self.timeout // 60))
                    raise cloud_fail(f"Облако не успело отдать итоги за {mins} мин.")
                snap = self.job(job_id)
                status = str(snap.get("status") or "")
                ready = _ready_stems(snap, stems)
                finals = int(snap.get("finals_ready") or 0)
                if status == "failed" and finals <= 0 and not inflight and not got:
                    err = snap.get("assemble_error") or ""
                    errors = snap.get("errors") or []
                    if errors and isinstance(errors, list):
                        err = err or str((errors[0] or {}).get("error") or "")
                    raise cloud_fail("Облачная обработка не удалась" + (f" ({redact(str(err), self.token)[:240]})" if err else "."))
                for stem in stems:
                    if stem in got or stem in inflight or stem not in ready:
                        continue
                    if len(inflight) >= 8:
                        break
                    inflight[stem] = pool.submit(self._fetch_verified, job_id, stem)
                finished = [stem for stem, fut in inflight.items() if fut.done()]
                for stem in finished:
                    got[stem] = inflight.pop(stem).result()
                    if progress:
                        try:
                            progress(len(got), len(stems))
                        except Exception:
                            pass
                if len(got) >= len(stems):
                    break
                if status == "failed" and not inflight and len(got) < len(stems):
                    missing = [s for s in stems if s not in got]
                    raise cloud_fail("Облако не собрало все итоги: " + ", ".join(missing[:6]) + ".")
                self.sleep(0.2 if inflight else 1.0)
        finally:
            pool.shutdown(wait=True, cancel_futures=True)
        return got


def _index_hit(cache, src: Path, preset_name: str, cfg: dict, chapter: str, page_key: str):
    preset = pipeline.get_preset(cfg, preset_name)
    src_hash = pipeline.src_sha1(cache, src)
    steps_fp = pipeline.page_steps_fp(preset, cfg, bool(preset.get("split_spreads", True)))
    got = cache.read_index(pipeline.index_key(src_hash, steps_fp))
    if not got:
        return None
    out = []
    for rec in got:
        item = dict(rec)
        item.update(
            src=str(src), page_key=page_key, chapter=chapter, preset=preset_name,
            cache={"final": "hit", "index": "hit", "upscale": (item.get("cache") or {}).get("upscale") or "hit"},
            timings={},
        )
        out.append(item)
    return out


def _finish_records(cache, src: Path, *, preset_name: str, cfg: dict, chapter: str, page_key: str,
                    halves: list[tuple[str, bytes]], from_scratch: bool, remote_stem: str, job_id: str) -> list[dict]:
    preset = pipeline.get_preset(cfg, preset_name)
    src_hash = pipeline.src_sha1(cache, src)
    steps_fp = pipeline.page_steps_fp(preset, cfg, bool(preset.get("split_spreads", True)))
    try:
        with Image.open(src) as im:
            src_size = [int(im.size[0]), int(im.size[1])]
    except OSError:
        src_size = None
    records = []
    for side, payload in halves:
        if not png_intact(payload):
            raise cloud_fail(f"Облако отдало не целый PNG L для {src.name}.")
        with Image.open(io.BytesIO(payload)) as im:
            im.load()
            final_size = [int(im.size[0]), int(im.size[1])]
            blob_key = pipeline.sha1_bytes(b"cloud|" + payload)
            path = cache.write_blob("final", blob_key, im, overwrite=from_scratch)
        page_id = src.stem + (f"_{side}" if side else "")
        rec = {
            "src": str(src),
            "src_hash": src_hash,
            "page_key": page_key,
            "page_id": page_id,
            "chapter": chapter,
            "preset": preset_name,
            "side": side or None,
            "src_size": src_size,
            "final_path": str(path),
            "final_hash": blob_key,
            "final_size": final_size,
            "final_mode": "L",
            "cache": {"upscale": "cloud", "final": "cloud", "index": "miss"},
            "timings": {},
            "engine": {"backend": "cloud"},
            "cloud": {"job_id": job_id, "remote_stem": remote_stem},
        }
        man = cache.page_manifest_path(chapter, page_id + "__" + preset_name)
        man.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        rec["manifest"] = str(man)
        records.append(rec)
    cache.write_index(pipeline.index_key(src_hash, steps_fp), records, src_hash=src_hash, steps_fp=steps_fp,
                      preset=preset_name, backend="cloud")
    return records


def png_intact(data: bytes) -> bool:
    """Целый PNG L: сигнатура, Image.verify и ненулевой размер. Битый ответ качается снова."""
    if not data or len(data) < 32 or not data.startswith(b"\x89PNG"):
        return False
    try:
        with Image.open(io.BytesIO(data)) as im:
            im.verify()
        with Image.open(io.BytesIO(data)) as im:
            im.load()
            if im.mode != "L" or im.size[0] < 1 or im.size[1] < 1:
                return False
    except Exception:
        return False
    return True


def _ready_stems(snap: dict, known: list[str]) -> set[str]:
    """Имена страниц, которые сервис уже положил в finals. Без списка — все, если счётчик полный."""
    raw = snap.get("final_pages")
    found: set[str] = set()
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                item = item.get("stem") or item.get("name") or ""
            name = Path(str(item)).name
            stem = Path(name).stem
            if stem.endswith("_L") or stem.endswith("_R"):
                stem = stem[:-2]
            if stem:
                found.add(stem)
    status = str(snap.get("status") or "")
    ready_n = int(snap.get("finals_ready") or 0)
    if status in ("done", "failed") or (known and ready_n >= len(known)):
        found.update(known)
    return found


def _download_halves(client: CloudClient, job_id: str, stem: str) -> list[tuple[str, bytes]]:
    single = client.get_bytes(f"/v1/jobs/{job_id}/finals/{stem}.png")
    if single and single.startswith(b"\x89PNG"):
        return [("", single)]
    left = client.get_bytes(f"/v1/jobs/{job_id}/finals/{stem}_L.png")
    right = client.get_bytes(f"/v1/jobs/{job_id}/finals/{stem}_R.png")
    halves = []
    if left and left.startswith(b"\x89PNG"):
        halves.append(("L", left))
    if right and right.startswith(b"\x89PNG"):
        halves.append(("R", right))
    if not halves:
        raise cloud_fail(f"Облако не отдало итог страницы {stem}.")
    return halves


def _unique_name(name: str, used: set[str]) -> str:
    if name not in used:
        used.add(name)
        return name
    stem, suffix = Path(name).stem, Path(name).suffix
    n = 2
    while f"{stem}-{n}{suffix}" in used:
        n += 1
    name = f"{stem}-{n}{suffix}"
    used.add(name)
    return name


def _plan_group(items: list[dict]) -> list[dict]:
    """Решает, слать URL или файл. Одинаковые имена в одной задаче — все файлами, с уникальными именами."""
    url_names = []
    for item in items:
        url = (item.get("urls") or [None])[0]
        url_names.append(cloud_filename(url) if url else None)
    from collections import Counter
    counts = Counter(n for n in url_names if n)
    collide = {n for n, c in counts.items() if c > 1}
    used: set[str] = set()
    planned = []
    for item, uname in zip(items, url_names):
        url = (item.get("urls") or [None])[0]
        if url and uname and uname not in collide:
            name = _unique_name(uname, used)
            planned.append({**item, "send_url": url, "upload_name": name})
        else:
            name = _unique_name(cloud_filename(Path(item["src"]).name), used)
            planned.append({**item, "send_url": None, "upload_name": name})
    return planned


def _submit_and_store(client: CloudClient, cache, plans: list[dict], *, cfg: dict, chapter: str,
                      from_scratch: bool, progress, cancelled, done_base: int, total: int) -> tuple[dict[int, list], int]:
    file_plans = [p for p in plans if not p.get("send_url")]
    url_plans = [p for p in plans if p.get("send_url")]
    payloads = []
    for plan in file_plans:
        src = Path(plan["src"])
        size = src.stat().st_size
        if size > MAX_UPLOAD:
            raise cloud_fail(f"Файл {src.name} больше 80 МиБ — облако его не примет.")
        payloads.append((plan["upload_name"], src.read_bytes()))  # JPEG/PNG как есть, без перекодирования
    preset = plans[0]["cloud_preset"]
    overrides = plans[0]["overrides"]
    via = []
    if file_plans:
        via.append(f"файлами {len(file_plans)}")
    if url_plans:
        via.append(f"ссылками {len(url_plans)}")
    client.say(f"  облако: пресет {preset}, " + ", ".join(via))
    created = client.create_job(
        preset=preset, overrides=overrides, title=chapter, files=payloads,
        urls=[p["send_url"] for p in url_plans],
    )
    job_id = str(created["job_id"])

    def on_page(done, _whole):
        if progress:
            progress("cloud", min(total, done_base + int(done)), total)

    send_plans = file_plans + url_plans
    stems = [Path(plan["upload_name"]).stem for plan in send_plans]
    by_stem = client.collect_finals(job_id, stems, progress=on_page, cancelled=cancelled)
    stored: dict[int, list] = {}
    for plan in send_plans:
        if cancelled and cancelled():
            raise RuntimeError("отменено")
        stem = Path(plan["upload_name"]).stem
        halves = by_stem[stem]
        recs = _finish_records(
            cache, Path(plan["src"]), preset_name=plan["preset_name"], cfg=cfg, chapter=chapter,
            page_key=plan["page_key"], halves=halves, from_scratch=from_scratch, remote_stem=stem, job_id=job_id,
        )
        stored[plan["index"]] = recs
        client.say(f"  {Path(plan['src']).name}: из облака ({len(recs)} стр.)")
    return stored, len(send_plans)


def run_cloud(files, *, chapter: str, preset: str | None = None, from_scratch: bool = False, log=None,
              live_config: dict | None = None, progress=None, cancelled=None, skip_legacy: bool = False,
              stage: str = "cloud", token=None, http=None, sleep=None, timeout: float | None = None,
              base: str | None = None, from_stage: str | None = None) -> list[dict]:
    """Обработать страницы в облаке и вернуть записи кеша в том же виде, что process_files.

    Переобработка с середины цепочки идёт по локальному кешу этапов и в облако не отправляется.
    """
    cfg = pipeline.proc_cfg(live_config)
    cache = pipeline.default_cache()
    resume = pipeline._resume_stage(from_stage, cfg, preset)
    if resume:
        return pipeline.run_resume(
            files, resume_at=resume, chapter=chapter, preset=preset, log=log, live_config=cfg,
            progress=progress, cancelled=cancelled, skip_legacy=skip_legacy, stage=stage,
            cache=cache, cfg=cfg, engine_hook=None,
        )
    files = [Path(p) for p in files]
    total = len(files)
    memo: dict = {}
    out_at: dict[int, list] = {}
    pending = []
    finished = 0
    claimed: list = []

    stage_rows = []
    seen_st = set()
    for src in files:
        name = pipeline.page_preset_for(Path(src), chapter, preset, cache)
        if not name:
            continue
        try:
            pr = pipeline.get_preset(cfg, name)
        except KeyError:
            continue
        for st in pipeline.enabled_stages(pr, cfg):
            if st["id"] not in seen_st:
                seen_st.add(st["id"])
                stage_rows.append(dict(st))

    def report(done: int) -> None:
        if stage_rows:
            state = "done" if total and done >= total else "run"
            pipeline._publish_stages(progress, [
                {"id": s["id"], "label": s["label"], "done": done, "total": max(1, total),
                 "state": state, "eta_s": None} for s in stage_rows
            ])
        if not progress:
            return
        try:
            progress("cloud" if pending else stage, done, max(1, total))
        except Exception:
            pass

    try:
        for i, src in enumerate(files):
            if cancelled and cancelled():
                raise RuntimeError("отменено")
            page_key = pipeline.page_key_of(chapter, src.name, src)
            name = pipeline.page_preset_for(src, chapter, preset, cache)
            if not name:
                if skip_legacy:
                    finished += 1
                    continue
                raise ValueError("пресет не выбран (режим «как сейчас» пайплайн не гоняет)")
            if not from_scratch:
                hit = _index_hit(cache, src, name, cfg, chapter, page_key)
                if hit:
                    out_at[i] = hit
                    finished += 1
                    if log:
                        log(f"  {src.name}: из кеша обработки ({len(hit)} стр.)")
                    continue
            cloud_preset, overrides = preset_to_cloud(name, cfg)
            pending.append({
                "index": i,
                "src": src,
                "page_key": page_key,
                "preset_name": name,
                "cloud_preset": cloud_preset,
                "overrides": overrides,
                "urls": urls_for_page(src, memo),
            })
        report(finished)
        kept = []
        for item in pending:
            src = Path(item["src"])
            if not pipeline.try_claim(cache, chapter, src.name, src=src):
                if from_scratch:
                    if log:
                        log(f"  {src.name}: уже считает другая машина, с нуля здесь не дублирую")
                    continue
                pipeline.wait_foreign_claim(cache, chapter, src.name, log=log, cancelled=cancelled, src=src)
                if not pipeline.try_claim(cache, chapter, src.name, src=src):
                    if log:
                        log(f"  {src.name}: захват всё ещё у другой машины — пропускаю")
                    continue
            claimed.append(src)
            kept.append(item)
        pending = kept
        if not pending:
            return [rec for i in range(total) for rec in out_at.get(i, [])]

        if token is None:
            token = load_token()
        if not token:
            raise cloud_fail(
                "Нет токена облака. Задайте переменную окружения MANGA_PIPELINE_TOKEN "
                "или положите токен одной строкой в файл %USERPROFILE%\\.manga_pipeline_token (вне репозитория)."
            )
        base = (base or base_url()).rstrip("/")
        if not base:
            raise cloud_fail(
                "Нет URL облака. Задайте переменную окружения MANGA_PIPELINE_URL "
                "или положите URL одной строкой в файл %USERPROFILE%\\.manga_pipeline_url (вне репозитория)."
            )
        client = CloudClient(
            base=base, token=token, http=http or default_http, log=log,
            sleep=sleep, timeout=timeout if timeout is not None else float(os.environ.get("MANGA_PIPELINE_TIMEOUT") or 3 * 3600),
        )
        try:
            info = client.health()
        except CloudPipelineError:
            raise
        except Exception as exc:
            raise cloud_fail(f"Облако manga-pipeline-api недоступно ({redact(exc, token)}).") from None
        presets = info.get("presets") or []
        unknown = sorted({p["cloud_preset"] for p in pending if presets and p["cloud_preset"] not in presets})
        if unknown:
            raise cloud_fail("В облаке нет пресета: " + ", ".join(unknown) + ".")

        groups: dict[str, list] = {}
        order: list[str] = []
        for item in pending:
            key = item["cloud_preset"] + "|" + pipeline.canonical(item["overrides"] or {})
            if key not in groups:
                order.append(key)
                groups[key] = []
            groups[key].append(item)

        sent_done = finished
        for key in order:
            if cancelled and cancelled():
                raise RuntimeError("отменено")
            plans = _plan_group(groups[key])
            use_urls = any(p.get("send_url") for p in plans)

            def _store(current):
                return _submit_and_store(
                    client, cache, current, cfg=cfg, chapter=chapter, from_scratch=from_scratch,
                    progress=progress, cancelled=cancelled, done_base=sent_done, total=max(1, total),
                )

            try:
                stored, count = _store(plans)
            except CloudPipelineError as exc:
                text = str(exc)
                # ссылки часто без Referer не качаются; файл с диска — запасной путь. 401/400 повтор не лечит.
                if not use_urls or any(mark in text for mark in ("401", "токен", "токена", "ответило 4", "больше 80")):
                    raise
                client.say("  облако не скачало исходники по ссылкам, отправляю файлы")
                for plan in plans:
                    plan["urls"] = []
                    plan["send_url"] = None
                stored, count = _store(_plan_group(plans))
            out_at.update(stored)
            sent_done += count
            report(min(total, sent_done))
        return [rec for i in range(total) for rec in out_at.get(i, [])]
    finally:
        for src in claimed:
            pipeline.release_claim(cache, chapter, Path(src).name, src=Path(src))
        pipeline.src_memo_flush(cache)
