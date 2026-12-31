"""Local encode Arq worker settings (FFmpeg-only delivery work)."""

from __future__ import annotations

from arq.connections import RedisSettings

from app.config import get_settings
from app.shared.runtime_admission import record_ready
from app.workers.jobs import JOB_FUNCTIONS


def _redis_settings() -> RedisSettings:
    settings = get_settings()
    return RedisSettings.from_dsn(settings.redis_url)


async def startup(_ctx: object) -> None:
    record_ready("worker-encode")


class WorkerSettings:
    """Arq WorkerSettings for the dedicated local encode queue."""

    functions = JOB_FUNCTIONS
    on_startup = startup
    redis_settings = _redis_settings()
    queue_name = get_settings().arq_encode_queue_name
    max_jobs = get_settings().arq_encode_max_jobs
    max_tries = 400
    job_timeout = 1800
    keep_result = 60
