"""Политика облачного задания manga-pipeline-api.

Исходник живого Modal-приложения в этот репозиторий не входил. Эти функции
вставляются в сервис (создание задания, конец GPU-страницы, сборка PDF).
Пока их нет на Modal, панель всё равно не ждёт PDF: она качает finals и
передаёт skip_assemble.

Деплой после вставки в текущий сервис (из корня репозитория, с modal token):

    modal deploy print_layout/modal_pipeline_app.py

Не деплоить, пока Виталий не скажет «да». Starter-план Modal — не больше 10 GPU.
"""
from __future__ import annotations

import json
import os

# Запас до потолка Starter (10 GPU), чтобы одно задание не занимало весь план.
DEFAULT_MAX_CONTAINERS = 8
STARTER_GPU_CAP = 10
# Секунды простоя контейнера после выхода из GPU-функции. PDF этот контейнер не ждёт.
GPU_SCALEDOWN_S = 2


def _as_bool(value) -> bool:
    if value is True or value == 1:
        return True
    if isinstance(value, str) and value.strip().lower() in ("1", "true", "yes", "on"):
        return True
    return False


def _overrides(body: dict) -> dict:
    raw = body.get("overrides") if isinstance(body, dict) else None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    return raw if isinstance(raw, dict) else {}


def _step_off(overrides: dict, step: str) -> bool:
    row = overrides.get(step)
    return isinstance(row, dict) and row.get("on") is False


def assemble_wanted(body: dict | None) -> bool:
    """Старый клиент без флага — PDF собирается, как раньше.

    skip_assemble или оба шага pdf и layout явно выключены — page_pdfs, sheets,
    pages.pdf и chapter.pdf не строить.
    """
    body = body or {}
    if _as_bool(body.get("skip_assemble")):
        return False
    ov = _overrides(body)
    if _step_off(ov, "pdf") and _step_off(ov, "layout"):
        return False
    return True


def max_containers(explicit: int | None = None) -> int:
    """Сколько GPU-контейнеров поднимать. Потолок — 10 (Starter)."""
    if explicit is None:
        raw = (os.environ.get("MANGA_PIPELINE_MAX_CONTAINERS") or "").strip()
        if raw:
            try:
                explicit = int(raw)
            except ValueError:
                explicit = DEFAULT_MAX_CONTAINERS
        else:
            explicit = DEFAULT_MAX_CONTAINERS
    return max(1, min(STARTER_GPU_CAP, int(explicit)))


def gpu_function_options(explicit: int | None = None) -> dict:
    """Аргументы Modal-функции страницы. Контейнер гаснет сразу после gpu_done."""
    return {
        "gpu": "L4",
        "max_containers": max_containers(explicit),
        "scaledown_window": GPU_SCALEDOWN_S,
        "timeout": 30 * 60,
    }


class JobState:
    """Состояние задания на Volume: finals готовы — и, если PDF не нужен, задание done.

    GPU-функция после записи final возвращает release_gpu и выходит. Сборку PDF,
    если она нужна, делает отдельный CPU-шаг, не держа видеокарту.
    """

    def __init__(self, total: int, assemble: bool):
        self.total = max(0, int(total))
        self.assemble = bool(assemble)
        self.status = "queued"
        self.final_pages: list[str] = []
        self.finals_ready = 0
        self.sources_done = 0
        self.gpu_open = 0
        self.pdf_paths: list[str] = []

    def snapshot(self) -> dict:
        return {
            "status": self.status,
            "total": self.total,
            "sources_done": self.sources_done,
            "finals_ready": self.finals_ready,
            "final_pages": list(self.final_pages),
            "assemble": self.assemble,
        }

    def on_gpu_page_done(self, stem: str) -> dict:
        """Один final записан. Контейнер GPU нужно отпустить сразу."""
        stem = str(stem)
        if stem not in self.final_pages:
            self.final_pages.append(stem)
        self.finals_ready = len(self.final_pages)
        self.sources_done = self.finals_ready
        self.gpu_open = max(0, self.gpu_open - 1)
        if self.total and self.finals_ready >= self.total:
            self.status = "assembling" if self.assemble else "done"
        else:
            self.status = "running"
        return {"release_gpu": True, "status": self.status}

    def on_assemble_finished(self, wrote: list[str] | None = None) -> dict:
        if not self.assemble:
            self.pdf_paths = []
            if self.total and self.finals_ready >= self.total:
                self.status = "done"
            return self.snapshot()
        self.pdf_paths = list(wrote or [])
        if self.total and self.finals_ready >= self.total:
            self.status = "done"
        return self.snapshot()


def job_from_request(body: dict, total: int) -> JobState:
    return JobState(total, assemble_wanted(body))
