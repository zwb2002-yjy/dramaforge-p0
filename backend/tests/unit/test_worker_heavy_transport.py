"""Exercise Heavy's Arq CLI and Redis job pipeline with in-memory streams."""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import hiredis
import pytest
from arq.cli import cli
from arq.connections import ArqRedis, RedisSettings
from arq.constants import in_progress_key_prefix, job_key_prefix
from arq.jobs import serialize_job
from arq.utils import timestamp_ms
from arq.worker import Worker, func
from click.testing import CliRunner
from redis.exceptions import TimeoutError as RedisTimeoutError

JOB = "node-run:fixture:heavy"
JOB_KEY = (job_key_prefix + JOB).encode()
NODE_RUN = "8dee8227-bf19-44cb-8e59-3f4adb86a7da"


def _bulk(value: bytes) -> bytes:
    return b"$%d\r\n%s\r\n" % (len(value), value)


class _RedisWire:
    def __init__(self, fault: str) -> None:
        self.fault = fault
        self.job_window = False
        self.job_dials = 0
        self.commands: list[tuple[bytes, ...]] = []
        self.job = serialize_job("local_job", (NODE_RUN,), {}, None, timestamp_ms())

    async def open_connection(self, **_kwargs: Any) -> tuple[asyncio.StreamReader, _RedisWriter]:
        if self.job_window:
            self.job_dials += 1
            if self.fault == "cancel" and self.job_dials == 1:
                task = asyncio.current_task()
                assert task is not None
                task.cancel()
                await asyncio.sleep(0)
            if (self.fault == "dial-once" and self.job_dials == 1) or (
                self.fault == "dial-twice" and self.job_dials <= 2
            ):
                raise TimeoutError("simulated transport timeout")
        reader = asyncio.StreamReader()
        return reader, _RedisWriter(self, reader)


class _RedisWriter:
    def __init__(self, wire: _RedisWire, reader: asyncio.StreamReader) -> None:
        self.wire = wire
        self.reader = reader
        self.transport = SimpleNamespace(get_extra_info=lambda _name: None)
        self.parser = hiredis.Reader()
        self.transaction: list[tuple[bytes, ...]] | None = None
        self.fail_drain = False

    def writelines(self, chunks: list[bytes]) -> None:
        self.parser.feed(b"".join(chunks))
        while (parts := self.parser.gets()) is not False:
            args = tuple(parts)
            self.wire.commands.append(args)
            verb = args[0]
            if verb == b"MULTI":
                self.transaction = []
            elif verb == b"EXEC":
                assert self.transaction is not None
                commands, self.transaction = self.transaction, None
                if (b"GET", JOB_KEY) in commands and self.wire.fault == "read":
                    self.reader.set_exception(TimeoutError("simulated Redis reply timeout"))
                    continue
                replies = b"".join(self._reply(command) for command in commands)
                self.reader.feed_data(b"*%d\r\n" % len(commands) + replies)
                self.fail_drain = (b"GET", JOB_KEY) in commands and self.wire.fault == "write"
                continue
            elif self.transaction is not None:
                self.transaction.append(args)
                self.reader.feed_data(b"+QUEUED\r\n")
                continue
            if self.wire.job_window and self.wire.fault == "handshake" and verb == b"SELECT":
                self.reader.set_exception(TimeoutError("simulated Redis handshake timeout"))
            else:
                self.reader.feed_data(self._reply(args))

    def _reply(self, args: tuple[bytes, ...]) -> bytes:
        match args[0]:
            case b"INFO":
                return _bulk(b"")
            case b"PING":
                return b"+PONG\r\n"
            case b"GET":
                assert args == (b"GET", JOB_KEY)
                return _bulk(self.wire.job)
            case b"DBSIZE" | b"INCRBY" | b"EXPIRE" | b"DEL" | b"ZREM":
                return b":1\r\n"
            case b"CLIENT" | b"SELECT" | b"PSETEX" | b"SET" | b"MULTI":
                return b"+OK\r\n"
            case _:
                raise AssertionError(f"unexpected Redis command: {args!r}")

    async def drain(self) -> None:
        if self.fail_drain:
            raise TimeoutError("simulated failure after Redis write")

    def close(self) -> None:
        self.reader.feed_eof()

    async def wait_closed(self) -> None:
        pass


@pytest.mark.parametrize(
    ("fault", "dials", "job_reads", "completed", "failure"),
    [
        ("none", 1, 1, True, None),
        ("dial-once", 2, 1, True, None),
        ("dial-twice", 2, 0, False, RedisTimeoutError),
        ("write", 1, 1, False, RedisTimeoutError),
        ("read", 1, 1, False, RedisTimeoutError),
        ("handshake", 1, 0, False, RedisTimeoutError),
        ("cancel", 1, 0, False, asyncio.CancelledError),
    ],
)
def test_heavy_cli_reconnects_only_before_sending_job_commands(
    monkeypatch: pytest.MonkeyPatch,
    fault: str,
    dials: int,
    job_reads: int,
    completed: bool,
    failure: type[BaseException] | None,
) -> None:
    from app.workers import heavy, jobs

    wire = _RedisWire(fault)
    calls: list[tuple[str, int, str]] = []
    outcomes: list[BaseException] = []
    ready = Mock()

    async def local_job(ctx: dict[str, Any], run_id: str) -> None:
        calls.append((ctx["job_id"], ctx["job_try"], run_id))

    async def poll_one_job(worker: Worker) -> None:
        await worker.pool.psetex(in_progress_key_prefix + JOB, 1_810_000, b"1")
        await worker.pool.connection_pool.disconnect()
        wire.job_window = True
        try:
            await worker.run_job(JOB, timestamp_ms())
        except (Exception, asyncio.CancelledError) as exc:
            outcomes.append(exc)
            raise
        finally:
            wire.job_window = False

    monkeypatch.setattr(
        jobs, "get_settings", lambda: SimpleNamespace(runtime_admission_mode="maintenance")
    )
    monkeypatch.setattr(jobs, "record_ready", ready)
    monkeypatch.setattr(heavy.WorkerSettings, "redis_settings", RedisSettings(database=14))
    monkeypatch.setattr(heavy.WorkerSettings, "functions", [func(local_job, name="local_job")])
    monkeypatch.setattr(heavy.WorkerSettings, "on_shutdown", AsyncMock())
    monkeypatch.setattr(heavy.WorkerSettings, "handle_signals", False, raising=False)
    monkeypatch.setattr(heavy.WorkerSettings, "max_burst_jobs", 1, raising=False)
    monkeypatch.setattr(Worker, "_poll_iteration", poll_one_job)
    monkeypatch.setattr(asyncio, "open_connection", wire.open_connection)
    monkeypatch.setattr("arq.cli.logging.config.dictConfig", Mock())
    monkeypatch.setattr(sys, "path", sys.path.copy())

    with asyncio.Runner() as runner:
        runner.get_loop()
        result = CliRunner().invoke(cli, ["app.workers.heavy.WorkerSettings", "--burst"])

    ready.assert_called_once_with("worker-heavy")
    assert wire.commands.count((b"PING",)) == 1
    lease = (b"PSETEX", (in_progress_key_prefix + JOB).encode(), b"1810000", b"1")
    assert wire.commands.count(lease) == 1
    assert wire.job_dials == dials
    assert wire.commands.count((b"GET", JOB_KEY)) == job_reads
    assert wire.commands.count((b"INCRBY", ("arq:retry:" + JOB).encode(), b"1")) == job_reads
    assert calls == ([(JOB, 1, NODE_RUN)] if completed else [])
    if failure is None:
        assert result.exit_code == 0, result.output
        assert outcomes == []
    else:
        assert len(outcomes) == 1
        assert isinstance(outcomes[0], failure)
        if failure is not asyncio.CancelledError:
            assert result.exception is outcomes[0]


async def test_heavy_tcp_pool_preserves_redis_options_and_limit() -> None:
    from app.workers.heavy_redis import HeavyRedisConnection, use_heavy_job_pool

    redis = ArqRedis(
        host="unused",
        port=6380,
        db=14,
        socket_connect_timeout=1,
        socket_timeout=7,
        socket_keepalive=True,
        health_check_interval=31,
        max_connections=4,
    )
    startup = redis.connection_pool
    options = startup.connection_kwargs.copy()

    await use_heavy_job_pool(redis)

    assert redis.connection_pool is not startup
    assert redis.connection_pool.connection_class is HeavyRedisConnection
    assert redis.connection_pool.connection_kwargs == options
    assert redis.connection_pool.max_connections == 4


@pytest.mark.parametrize("options", [{"ssl": True}, {"unix_socket_path": "/unused.sock"}])
async def test_heavy_leaves_tls_and_unix_pools_in_place(options: dict[str, Any]) -> None:
    from app.workers.heavy_redis import use_heavy_job_pool

    redis = ArqRedis(**options)
    startup = redis.connection_pool

    await use_heavy_job_pool(redis)

    assert redis.connection_pool is startup
