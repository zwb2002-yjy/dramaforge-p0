"""Prometheus metrics and process identity for service readiness."""

import hashlib
import json
import os
import socket
from pathlib import Path

from prometheus_client import Counter, Gauge, generate_latest

from app.config import Settings

REQUESTS_TOTAL = Counter(
    "dramaforge_http_requests_total",
    "Total HTTP requests handled by the API",
    ["method", "path", "status"],
)

OUTBOX_PENDING = Gauge(
    "dramaforge_outbox_pending",
    "Number of outbox events in pending status",
)

OUTBOX_OLDEST_WAIT_SECONDS = Gauge(
    "dramaforge_outbox_oldest_wait_seconds",
    "Age in seconds of the oldest pending outbox event",
)

OUTBOX_PUBLISHED_TOTAL = Counter(
    "dramaforge_outbox_published_total",
    "Outbox events successfully published",
)

OUTBOX_DEAD_LETTER_TOTAL = Counter(
    "dramaforge_outbox_dead_letter_total",
    "Outbox events moved to dead letter",
)

OUTBOX_REPLAY_TOTAL = Counter(
    "dramaforge_outbox_replay_total",
    "Human dead-letter replay attempts",
    ["result"],
)

SSE_RECONNECT_TOTAL = Counter(
    "dramaforge_sse_reconnect_total",
    "SSE clients resuming via Last-Event-ID",
)

FINAL_FILM_CLEANUP_FAILURES = Counter(
    "dramaforge_final_film_cleanup_failures_total",
    "Final Film upload cleanup failures retained for maintenance retry",
)


DIRECTOR_HISTORY_SEARCHES_TOTAL = Counter(
    "dramaforge_director_history_searches_total",
    "Director transcript search calls with authorized results or no matches",
    ["result"],
)

DIRECTOR_HISTORY_SEARCH_HITS_TOTAL = Counter(
    "dramaforge_director_history_search_hits_total",
    "Authorized Director transcript excerpts returned by search",
)


def metrics_payload() -> bytes:
    return generate_latest()


def process_start_tick(pid: int) -> str | None:
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[19]
    except (FileNotFoundError, IndexError):
        return None


def process_facts(settings: Settings, role: str) -> dict[str, str]:
    pid = os.getpid()
    profile = {
        "runtime_admission_mode": settings.runtime_admission_mode,
        "source_commit": settings.source_commit,
        "service": role,
    }
    return {
        **profile,
        "mode_config_hash": hashlib.sha256(
            json.dumps(profile, sort_keys=True).encode()
        ).hexdigest(),
        "process_id": f"{socket.gethostname()}:{pid}:{process_start_tick(pid) or 'unknown'}",
    }
