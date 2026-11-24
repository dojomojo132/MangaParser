"""Точка деплоя manga-pipeline-api.

Живой апскейл (descreen → 4× → кривая, Volume manga-pipeline-out) остаётся
в текущем приложении Modal. Сюда вынесена политика, которую сервис должен
вызвать, и параметры GPU. Этот файл сам модели не грузит.

После «да» Виталия, из корня репозитория, с уже выполненным `modal token set`:

    modal deploy print_layout/modal_pipeline_app.py

Если рабочий сервис — другой файл, перенесите туда `gpu_function_options`,
`job_from_request` и `on_gpu_page_done` и деплойте его. Не поднимайте второе
приложение с тем же именем поверх продакшена, не сверив исходник.

Поведение:
- без skip_assemble и без пары pdf/layout off PDF собирается, как у старых клиентов;
- skip_assemble или overrides pdf+layout off — не писать page_pdfs, sheets,
  pages.pdf, chapter.pdf; status=done сразу, когда finals_ready == total;
- GPU-функция возвращает release_gpu и выходит, scaledown_window=2 с;
- max_containers по умолчанию 8, не выше 10 (лимит Starter).
"""
from __future__ import annotations

from .cloud_service import (
    GPU_SCALEDOWN_S,
    JobState,
    assemble_wanted,
    gpu_function_options,
    job_from_request,
    max_containers,
)

APP_NAME = "manga-pipeline-api"
VOLUME_NAME = "manga-pipeline-out"

__all__ = [
    "APP_NAME",
    "GPU_SCALEDOWN_S",
    "VOLUME_NAME",
    "JobState",
    "assemble_wanted",
    "gpu_function_options",
    "job_from_request",
    "max_containers",
]


def deploy_note() -> str:
    n = max_containers()
    opts = gpu_function_options()
    return (
        f"modal deploy print_layout/modal_pipeline_app.py  "
        f"(gpu={opts['gpu']}, max_containers={n}, scaledown_window={opts['scaledown_window']}s)"
    )
