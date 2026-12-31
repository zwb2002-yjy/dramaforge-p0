"""Read the worker's role readiness and each queue's expiring ARQ heartbeat."""

from __future__ import annotations

import os
import signal
import sys
from types import FrameType

from app.workers.supervisor import HEARTBEAT_INTERVAL_SECONDS, ROLES

# ARQ sets the heartbeat TTL to its interval plus one second.
MAX_HEARTBEAT_TTL_MS = (HEARTBEAT_INTERVAL_SECONDS + 1) * 1000
PROBE_TIMEOUT_SECONDS = 3.0


def heartbeats_are_healthy(redis_url: str, queues: tuple[str, ...]) -> bool:
    # Lazy imports keep even dependency loading inside the CLI's wall-clock deadline.
    from redis import Redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    # Read the configured queue sentinels with one connection.
    with (
        Redis.from_url(
            redis_url,
            socket_connect_timeout=1,
            socket_timeout=1,
            retry_on_timeout=False,
            retry=Retry(NoBackoff(), 0),
        ) as client,
        client.pipeline(transaction=False) as pipe,
    ):
        for queue in queues:
            key = queue + ":health-check"
            pipe.get(key)
            pipe.pttl(key)
        results = pipe.execute()
    return len(results) == 2 * len(queues) and all(
        heartbeat and 0 < ttl_ms <= MAX_HEARTBEAT_TTL_MS
        for heartbeat, ttl_ms in zip(results[::2], results[1::2], strict=True)
    )


def _deadline_expired(signum: int, frame: FrameType | None) -> None:
    raise TimeoutError("worker health deadline exceeded")


def main() -> int:
    redis_url = os.environ.get("REDIS_URL", "")
    queues = (
        os.environ.get("ARQ_DEFAULT_QUEUE_NAME", "dramaforge:default"),
        os.environ.get("ARQ_HEAVY_QUEUE_NAME", "dramaforge:heavy"),
        os.environ.get("ARQ_ENCODE_QUEUE_NAME", "dramaforge:encode"),
        os.environ.get("DIRECTOR_QUEUE_NAME", "arq:director"),
    )
    if not redis_url.strip() or not all(queue.strip() for queue in queues):
        print("Health check failed: empty Redis URL or worker queue", file=sys.stderr)
        return 1

    # Runtime containers are Linux. Bound DNS/import/connect/read/close together;
    # socket timeouts alone do not cover DNS or dependency/connection teardown.
    previous_handler = signal.signal(signal.SIGALRM, _deadline_expired)
    signal.setitimer(signal.ITIMER_REAL, PROBE_TIMEOUT_SECONDS)
    try:
        from app.shared.runtime_admission import read_ready
        for role in ROLES:
            read_ready(role)
        healthy = heartbeats_are_healthy(redis_url, queues)
    except Exception as exc:
        # Do not print exception messages: Redis URLs may contain credentials.
        print(f"Health check failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)

    if not healthy:
        print("Health check failed: missing or expired queue heartbeat", file=sys.stderr)
        return 1
    # Only report success after both the read and connection cleanup complete.
    print("Health check successful: all worker roles and queue heartbeats are current")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
