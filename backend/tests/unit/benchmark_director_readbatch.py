"""Opt-in pytest entry. Use -s to print the paired synthetic report, without a latency gate."""

import asyncio
import json
from math import ceil
from time import perf_counter
from uuid import UUID

from app.contracts.agent import AgentMessage
from app.director.agent_harness import AgentLimits, DirectorAgentHarness
from app.director.agent_tools import ToolRegistry
from app.director.context_metrics import measure_context
from langgraph.checkpoint.memory import MemorySaver
from tests.unit.test_director_readbatch import READS, Chat

SAMPLES = 30
WARMUP = 2
READ_SECONDS = 0.012
CASES = ("serial", "parallel", "one_per_pass")


class Progress:
    """Measure each group from first dispatch to last ordered result, excluding model time."""

    def __init__(self):
        self.started = None
        self.first_result = None
        self.tools_ms = 0.0
        self.results = []

    async def thinking(self, step):
        self.started = None

    async def tool_call(self, step, name):
        if self.started is None:
            self.started = perf_counter()

    async def tool_result(self, step, name, *, ok):
        now = perf_counter()
        if ok and self.first_result is None:
            self.first_result = now
        self.results.append((name, ok))
        if self.started is not None:
            self.tools_ms += (now - self.started) * 1000
            self.started = now


async def _sample(case, tools):
    chat = Chat(parallel=case != "serial", single=case == "one_per_pass")
    binding = chat.model.for_turn_tools(tools, allow_parallel=True)
    enabled = binding.parallel_enabled
    assert enabled == (case != "serial")
    progress = Progress()
    preflight_ms = model_ms = 0.0
    active = peak = 0
    requests = []
    read_ms = {}
    identity = UUID(int=1)

    async def model(messages, step):
        nonlocal preflight_ms, model_ms
        prepared = binding.prepare_request(messages=messages, tools=tools)
        requests.append(prepared.payload)
        before = perf_counter()
        prepared.context_budget_receipt = await binding.preflight_context(prepared)
        checked = perf_counter()
        preflight_ms += (checked - before) * 1000
        response = await binding.generate(
            messages=messages, tools=tools, prepared_request=prepared, project_id=identity,
            workspace_id=identity, actor_id=identity, turn_id=identity,
            invocation_id=UUID(int=step),
        )
        model_ms += (perf_counter() - checked) * 1000
        return response

    async def tool(call, step):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        before = perf_counter()
        await asyncio.sleep(READ_SECONDS)
        read_ms[call.name] = (perf_counter() - before) * 1000
        active -= 1
        return {"call_id": call.call_id, "ok": True, "data": {"fact": f"sample-{call.name}"}}

    async def guard():
        pass

    harness = DirectorAgentHarness(
        checkpointer=MemorySaver(), limits=AgentLimits(), model=model, tool=tool, guard=guard,
        stream=progress, tools=tools, read_only_tools=frozenset(READS),
        parallel_reads=frozenset(READS) if enabled else frozenset(),
    )
    start = perf_counter()
    state = await harness.run(
        messages=[AgentMessage(role="user", content="核对项目、素材与场次。")],
        checkpoint_key="synthetic",
    )
    elapsed_ms = (perf_counter() - start) * 1000
    usage = [measure_context(
        step=step, messages=request.messages, tools=tools, budget=chat.budget,
        receipt=request.context_budget_receipt, original_messages=None,
        omitted_history_groups=0, window_omitted_groups=0,
    ) for step, request in enumerate(requests, 1)]
    receipts = [row for row in chat.sent[-1]["messages"] if row["role"] == "tool"]
    hits = sum(
        row["tool_call_id"] == name
        and json.loads(row["content"]).get("data") == {"fact": f"sample-{name}"}
        for name, row in zip(READS, receipts, strict=False)
    )
    assert all(row["parallel_tool_calls"] is enabled for row in chat.checked + chat.sent)
    return {
        "elapsed_ms": elapsed_ms, "model_ms": model_ms, "preflight_ms": preflight_ms,
        "tools_ms": progress.tools_ms, **{f"{k}_ms": v for k, v in read_ms.items()},
        "first_result_ms": (
            (progress.first_result - start) * 1000 if progress.first_result else None
        ),
        "model_calls": len(chat.sent), "preflights": len(chat.checked), "peak_reads": peak,
        "estimated_input_tokens": sum(item["estimated_prompt_tokens"] for item in usage),
        "tool_schema_share": sum(item["tools_schema_bytes"] for item in usage)
        / sum(item["prompt_bytes"] for item in usage),
        "hits": hits,
        "completed": (
            state["stop_reason"] == "completed" and state["answer"] == "Ready"
            and progress.results == [(name, True) for name in READS]
            and hits == len(receipts) == len(READS)
        ),
    }


def _summary(samples):
    def percentiles(key):
        values = sorted(row[key] for row in samples if row.get(key) is not None)
        return {
            f"p{p}": round(values[ceil(p * len(values) / 100) - 1], 4) if values else None
            for p in (50, 95)
        }

    n = len(samples)
    completed = sum(row["completed"] for row in samples)
    keys = sorted(set().union(*(row.keys() for row in samples)) - {"hits", "completed"})
    return {
        "samples": n, "completion_rate": completed / n, "failure_rate": (n - completed) / n,
        "hit_rate": sum(row["hits"] for row in samples) / (n * len(READS)),
        **{key: percentiles(key) for key in keys},
    }


async def test_paired_synthetic_read_batch():
    tools = ToolRegistry().openai_tools(names=frozenset(READS))
    rows = {case: [] for case in CASES}
    for index in range(-WARMUP, SAMPLES):
        for case in CASES if index % 2 == 0 else reversed(CASES):
            sample = await _sample(case, tools)
            if index >= 0:
                rows[case].append(sample)
    report = {case: _summary(samples) for case, samples in rows.items()}
    baseline = report["serial"]["tools_ms"]["p95"]
    print(json.dumps({
        "scenario": "synthetic chat and preflight, three fixed-delay reads, memory checkpoints",
        "upstream_calls_per_reply": {"serial": 3, "parallel": 3, "one_per_pass": 1},
        "warmup_per_case": WARMUP, "read_ms": READ_SECONDS * 1000, "max_concurrency": 3,
        "queue_ms": None, "reported_input_tokens": None,
        "excludes": ["worker queue", "database", "network", "provider", "graph compilation"],
        "percentiles": "nearest rank", "cases": report,
        "tools_p95_reduction": 1 - report["parallel"]["tools_ms"]["p95"] / baseline,
    }, sort_keys=True))
    for case, samples in rows.items():
        for row in samples:
            assert row["completed"]
            assert row["peak_reads"] == (3 if case == "parallel" else 1)
            assert row["model_calls"] == row["preflights"] == (4 if case == "one_per_pass" else 2)
