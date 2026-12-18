"""Owner-selected media travels through acceptance, the worker journal and the Proxy."""

import asyncio
import base64
import hashlib
import io
import json
import subprocess
from dataclasses import replace
from uuid import uuid4

import httpx
import pytest
from app.access.egress_models import ProviderDestinationRevision
from app.access.models import Project, User
from app.access.project_data_policy import ProjectDataPolicy
from app.assets.models import Shot
from app.assets.source_use import SourceUseService
from app.assets.vision_media import prepare_vision_frame
from app.config import Settings
from app.contracts.agent import AgentMessage
from app.delivery.models import HumanReviewDecision
from app.director.agent_contracts import AgentRequest, AgentThreadCreate
from app.director.agent_service import DirectorAgentService
from app.director.invocation_models import DirectorInvocation
from app.director.text_gate import TEXT_CONNECTION_CONCURRENCY, text_submission_gate
from app.director.text_transport import ResolvedAgentTextModel
from app.execution.models import Artifact, NodeRun, ProviderOperation
from app.production.application.run_facts import ProductionRunFacts
from app.providers.litellm_adapter import LiteLLMModelAdapter
from app.providers.litellm_gateway.management import GatewayReference
from app.providers.litellm_gateway.model_catalog import litellm_logical_manifest
from app.providers.models import ProviderConnection
from app.providers.registry import ModelRegistry
from app.providers.text_model import CapabilityTextModel
from app.security.models import EncryptedProviderCredential
from app.shared.errors import ValidationAppError
from app.storage.minio_store import reset_object_store_for_tests
from PIL import Image
from sqlalchemy import func, select
from test_director_agent_service import agent_world as agent_world
from test_director_agent_service import execute
from tests.unit.test_review_gate import _review_run


def test_current_vision_stays_on_the_request_when_the_user_interjects():
    model = ResolvedAgentTextModel(
        model_id="frozen", resolution={}, text_model=None, native_options={},
    )
    messages = [
        AgentMessage(role="user", content=text) for text in ("Earlier", "Describe", "Focus")
    ]
    prepared = model.prepare_request(
        messages=messages, tools=[], images=(b"synthetic-png",), current_user_groups=2,
    )
    assert [message.content for message in prepared.payload.messages] == [
        "Earlier", "Describe", "Focus",
    ]
    assert [len(message.media_parts) for message in prepared.payload.messages] == [0, 1, 0]

@pytest.mark.parametrize(
    "case", [
        "still", "video", "text_only", "local_only", "revoked", "wrong_bytes",
        "gate_stop", "gate_revoke", "gate_connection", "gate_timeout", "gate_allowed",
        "history_window", "history_revoked", "history_egress_revoked", "history_reconnect",
        "frame_review", "frame_review_missing", "frame_review_revoked", "frame_review_text_only",
        "frame_review_stale", "frame_review_not_candidate", "frame_review_unwired",
        "frame_review_formal",
    ]
)
async def test_selected_media_reaches_only_an_admitted_vision_turn(
    agent_world, case, monkeypatch, tmp_path
):
    w = agent_world
    store = reset_object_store_for_tests()
    incoming = []
    gated = case.startswith("gate_")
    reviewing = case.startswith("frame_review")
    if reviewing and case not in {"frame_review_unwired", "frame_review_formal"}:
        w = replace(w, service=DirectorAgentService(
            w.factory, actor_id=w.service.actor_id, workspace_id=w.service.workspace_id,
            project_id=w.service.project_id, run_production_factory=ProductionRunFacts,
        ))
    is_video = case == "video" or reviewing
    if is_video:
        path = tmp_path / "scene.mp4"
        subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=c=blue:s=96x64:r=24:d=1",
                *(
                    ["-f", "lavfi", "-i", "color=c=red:s=96x64:r=24:d=1",
                     "-filter_complex", "[0:v][1:v]concat=n=2:v=1:a=0"]
                    if reviewing else []
                ),
                "-threads", "1",
                "-c:v",
                "libx264",
                str(path),
            ],
            check=True,
        )
        raw, mime = path.read_bytes(), "video/mp4"
    else:
        source = io.BytesIO()
        Image.new("RGB", (1500, 750), "red").save(source, "PNG")
        raw, mime = source.getvalue(), "image/png"
    stored = await store.put_bytes(object_key="test/scene", data=raw, mime_type=mime)
    conn_id, deploy = uuid4(), uuid4()
    alias = f"df-{deploy.hex}"
    ref = GatewayReference(
        deployment_id=deploy,
        workspace_id=w.service.workspace_id,
        connection_id=conn_id,
        alias=alias,
        remote_model_id="fixture",
        config_hash="a" * 64,
        request_id=uuid4(),
        request_fingerprint="b" * 64,
        state="ready",
        contract_profile="chat_tools_vision_v1",
    )
    manifest = litellm_logical_manifest(alias).model_copy(
        update={"id": f"litellm/{conn_id}/{alias}"}
    )
    manifest.metadata.update(
        contract_profile=ref.contract_profile, gateway_reference=ref.execution_reference()
    )

    async def response(request):
        incoming.append(json.loads(request.content))
        if case == "gate_allowed":
            assert gate.locked()
            async with w.factory() as session:
                assert await session.scalar(select(DirectorInvocation.status).where(
                    DirectorInvocation.turn_id == receipt.turn_id,
                )) == "submission_started"
        if reviewing:
            frames = incoming[-1]["messages"][-1]["content"][1:]
            assert len(frames) == 2
            colors = [
                Image.open(io.BytesIO(base64.b64decode(
                    item["image_url"]["url"].split(",", 1)[1],
                ))).getpixel((0, 0))
                for item in frames
            ]
            assert colors[0][2] > colors[0][0] and colors[1][0] > colors[1][2]
        answer = json.dumps({"observations": [
            {
                "frame": 3 if case == "frame_review_missing" else 2,
                "assessment": "issue",
                "detail": "从蓝色画面变为红色",
            },
        ]}) if reviewing else "已收到画面"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {"role": "assistant", "content": answer},
                        "finish_reason": "stop",
                    }
                ]
            },
        )

    registry = ModelRegistry()
    registry.register(
        manifest,
        LiteLLMModelAdapter(
            manifest,
            settings=Settings(
                app_env="test",
                litellm_gateway_url="https://synthetic.example",
                litellm_api_key="fixture",
            ),
            transport=httpx.MockTransport(response),
        ),
    )
    model = ResolvedAgentTextModel(
        manifest.id,
        {
            "model_id": manifest.id,
            "gateway_reference": ref.execution_reference(),
            "text_capabilities": {
                "image_input": case not in {"text_only", "frame_review_text_only"},
            },
        },
        CapabilityTextModel(registry, model_id=manifest.id),
        {},
    )

    async def resolve(session, **_):
        if case == "gate_connection":
            current = await session.get(ProviderConnection, conn_id)
            if not current.enabled:
                return replace(model, resolution={
                    **model.resolution, "connection_revision_id": "replaced-in-queue",
                })
        return model

    monkeypatch.setattr("app.director.text_admission.resolve_agent_text_model", resolve)
    async with w.factory() as session:
        project = await session.get(Project, w.service.project_id)
        actor = await session.get(User, w.service.actor_id)
        cred = EncryptedProviderCredential(
            workspace_id=project.workspace_id,
            provider="litellm",
            revision_no=1,
            ciphertext="fixture",
            key_version="v1",
        )
        session.add(cred)
        await session.flush()
        connection = ProviderConnection(
            id=conn_id,
            workspace_id=project.workspace_id,
            provider_type="litellm",
            protocol_profile="openai_chat_v1",
            display_name="fixture",
            base_url="http://proxy:4000",
            credential_id=cred.id,
            enabled=True,
            verification_status="gateway_registered",
            gateway_ref=ref.model_dump(mode="json"),
            created_by=actor.id,
            updated_by=actor.id,
        )
        dest = ProviderDestinationRevision(
            workspace_id=project.workspace_id,
            binding_ref=manifest.id,
            revision=1,
            origin_expected_revision=0,
            upstream_origin="https://upstream.example:443",
            processing_location="external",
            purposes=["director_text", "vision_input"],
            declaration_hash="e" * 64,
            configuration_hash="f" * 64,
            route_manifest={"gateway_reference": ref.execution_reference()},
            location_evidence={},
            created_by=actor.id,
        )
        art = Artifact(
            project_id=project.id,
            artifact_type="video" if is_video else "image",
            storage_state="available",
            object_key=stored.object_key,
            content_hash=stored.content_hash,
            mime_type=mime,
            byte_size=len(raw),
        )
        session.add_all([connection, dest, art])
        await session.flush()
        if reviewing:
            shot = await session.get(Shot, w.shot_id)
            assert shot is not None
            run = await _review_run(
                session, project_id=project.id, shot_id=shot.id, created_by=actor.id,
                node_key="video", review_artifact_id=art.id,
            )
            art.produced_by_run_id = run.id
            if case == "frame_review_not_candidate":
                # Still the same project's Shot, but the run is not a successful candidate.
                run.status = "failed"
            if case == "frame_review_formal":
                # The exact current Formal pointer is already a scoped Shot fact.
                shot.formal_video_artifact_id = art.id
            shot_version = shot.version
        grant = await SourceUseService(session, actor=actor, project=project).declare(
            artifact_id=art.id,
            allowed_uses=["external_processing"],
            statement="本地合成样例",
            request_key="source",
        )
        if case == "local_only":
            await ProjectDataPolicy(session, actor=actor, project=project).put(
                expected_revision=0,
                mode="local_only",
                allowed_destination_revision_ids=[],
                allowed_purposes=[],
            )
        await session.commit()
    thread = await w.service.open_thread(AgentThreadCreate())
    part = {
        "kind": "artifact",
        "artifact_id": str(art.id),
        "expected_content_hash": art.content_hash,
        "transform": {"max_edge": 64, "frame_time_ms": 500}
        if is_video
        else {"max_edge": 64},
    }
    ask = {"content": "请描述", "request_key": "vision-turn", "media_parts": [part]}
    if reviewing:
        ask.update(
            frame_review=True,
            media_parts=[
                {**part, "transform": {"max_edge": 64, "frame_time_ms": time}}
                for time in (250, 1250)
            ],
            ui_context={"selected_refs": [
                {"kind": "shot", "id": str(w.shot_id)},
                {"kind": "artifact", "id": str(art.id)},
            ]},
            expected_versions={
                f"shot:{w.shot_id}": shot_version + (case == "frame_review_stale"),
            },
        )
        with pytest.raises(ValueError, match="exact frames"):
            AgentRequest.model_validate({**ask, "media_parts": []})
    if case == "gate_timeout":
        ask["limits"] = {"deadline_seconds": 5}
    request = AgentRequest.model_validate(ask)
    denied = {
        "text_only": "VISION_MODEL_UNSUPPORTED",
        "local_only": "EGRESS_LOCAL_ONLY",
        "frame_review_text_only": "VISION_MODEL_UNSUPPORTED",
        "frame_review_stale": "FRAME_REVIEW_TARGET_STALE",
        "frame_review_not_candidate": "FRAME_REVIEW_TARGET_UNAVAILABLE",
        "frame_review_unwired": "FRAME_REVIEW_TARGET_UNAVAILABLE",
    }
    if case in denied:
        with pytest.raises(ValidationAppError) as err:
            await w.service.accept(thread.id, request, model=model)
        assert err.value.details["code"] == denied[case]
        assert err.value.details["request_accepted"] is False and not incoming
        return
    receipt, new = await w.service.accept(thread.id, request, model=model)
    assert new and not incoming

    async def revoke():
        async with w.factory() as session:
            await SourceUseService(session, actor=actor, project=project).declare(
                artifact_id=art.id,
                state="revoked",
                allowed_uses=[],
                statement="",
                request_key="withdraw",
                expected_version=grant.result_version,
            )
            await session.commit()

    if case in {"revoked", "frame_review_revoked"}:
        await revoke()
    if case == "wrong_bytes":
        await store.put_bytes(object_key=stored.object_key, data=b"0" * len(raw), mime_type=mime)
    if gated:
        # Occupy the real per-connection gate before adoption. Cross the exact
        # acquire boundary, then update the durable facts in a separate session.
        gate = text_submission_gate(model.resolution)
        for _ in range(TEXT_CONNECTION_CONCURRENCY):
            await gate.acquire()
        waiting = asyncio.Event()
        acquire = gate.acquire

        async def observe_wait():
            waiting.set()
            return await acquire()

        monkeypatch.setattr(gate, "acquire", observe_wait)
        execution = asyncio.create_task(execute(w, receipt, model=model))
        freed = 0
        try:
            await asyncio.wait_for(waiting.wait(), timeout=10)
            async with w.factory() as session:
                marker = await session.scalar(select(DirectorInvocation.status).where(
                    DirectorInvocation.turn_id == receipt.turn_id,
                ))
            if case == "gate_stop":
                turn = await w.service.read_turn(receipt.turn_id)
                stopped = await w.service.stop(
                    receipt.turn_id, expected_revision=turn.revision,
                    request_key="stop-queued-send",
                )
                assert stopped.status == "cancelled"
            elif case == "gate_revoke":
                await revoke()
            elif case == "gate_connection":
                async with w.factory() as session:
                    current = await session.get(ProviderConnection, conn_id)
                    current.enabled = False
                    await session.commit()
            elif case == "gate_timeout":
                # Let the real harness deadline cancel the waiter without freeing the slot.
                await asyncio.wait_for(execution, timeout=10)
            elif case == "gate_allowed":
                # Only the worker's one slot is available during the actual call.
                gate.release()
                freed = 1
                await asyncio.wait_for(execution, timeout=10)
        finally:
            for _ in range(TEXT_CONNECTION_CONCURRENCY - freed):
                gate.release()
        result = await asyncio.wait_for(execution, timeout=10)
        if case != "gate_allowed":
            assert (marker, len(incoming)) == (None, 0)
            assert result.transport_status != "unknown_submission"
            async with w.factory() as session:
                assert await session.scalar(select(DirectorInvocation.status).where(
                    DirectorInvocation.turn_id == receipt.turn_id,
                )) is None
            if case == "gate_stop":
                assert result.status == "cancelled"
            else:
                assert result.stop_reason == (
                    "deadline_exceeded" if case == "gate_timeout" else "context_stale"
                )
            return
        assert marker is None
        assert not gate.locked()
    else:
        result = await execute(w, receipt, model=model)
    async with w.factory() as session:
        inv = await session.scalar(
            select(DirectorInvocation).where(DirectorInvocation.turn_id == receipt.turn_id)
        )
    if case in ("revoked", "wrong_bytes", "frame_review_revoked"):
        assert result.status == "failed" and not incoming and inv is None
        return
    assert result.status == "completed" and len(incoming) == 1
    content = incoming[0]["messages"][-1]["content"]
    assert content[0] == {"type": "text", "text": "请描述"}
    encoded = content[1]["image_url"]["url"].split(",", 1)[1]
    png = base64.b64decode(encoded, validate=True)
    assert Image.open(io.BytesIO(png)).size == ((64, 43) if is_video else (64, 32))
    evidence = inv.request_snapshot["media_parts"][0]
    assert evidence["content_hash"] == hashlib.sha256(png).hexdigest()
    assert evidence["expected_content_hash"] == stored.content_hash
    assert inv.request_snapshot["source_revisions"] == [str(grant.id)]
    assert inv.request_snapshot["egress_admission"]["required_purposes"] == [
        "director_text",
        "vision_input",
    ]
    history = await w.service.read_thread(thread.id)
    assert all(row["media_parts"][0]["artifact_id"] == str(art.id) for row in history["messages"])
    assert encoded not in json.dumps(inv.request_snapshot) and encoded not in str(history)
    if reviewing:
        assert not incoming[0].get("tools")
        wire = incoming[0]["messages"]
        assert any("1250" in message["content"] for message in wire if message["role"] == "system")
        observed = inv.request_snapshot["media_parts"]
        assert [item["transform"]["frame_time_ms"] for item in observed] == [250, 1250]
        reply = next(item for item in history["messages"] if item["role"] == "assistant")
        assert reply["frame_review"] is True
        assert "音频和字幕未检查" in reply["content"]
        assert "0.250 秒：没有可核对的结论" in reply["content"]
        async with w.factory() as session:
            shot = await session.get(Shot, w.shot_id)
            assert shot is not None
            assert shot.formal_video_artifact_id == (
                art.id if case == "frame_review_formal" else None
            )
            assert await session.scalar(select(func.count()).select_from(NodeRun)) == 1
            assert await session.scalar(select(func.count()).select_from(ProviderOperation)) == 0
            assert await session.scalar(select(func.count()).select_from(HumanReviewDecision)) == 0
        if case in {"frame_review", "frame_review_formal"}:
            assert "1.250 秒：可能的问题，从蓝色画面变为红色" in reply["content"]
        else:
            assert "1.250 秒：没有可核对的结论" in reply["content"]
            assert "从蓝色画面变为红色" not in reply["content"]
    same, new = await w.service.accept(thread.id, request, model=model)
    assert not new and same == receipt and len(incoming) == 1

    async def accept_followup(key, *, image_edge=None):
        payload = {"content": key, "request_key": key}
        if image_edge:
            payload["media_parts"] = [{**part, "transform": {"max_edge": image_edge}}]
        accepted, _ = await w.service.accept(
            thread.id, AgentRequest.model_validate(payload), model=model,
        )
        return accepted

    if case == "history_window":
        recent_ids = []
        for index in range(1, 4):
            prior = await accept_followup(f"Vision {index}", image_edge=64 + index * 2)
            assert (await execute(w, prior, model=model)).status == "completed"
            recent_ids.append(str(prior.turn_id))
        followup = await accept_followup("Describe the last three images")
        assert (await execute(w, followup, model=model)).status == "completed"
        user_parts = [msg["content"] for msg in incoming[-1]["messages"] if msg["role"] == "user"]
        assert user_parts[0] == "请描述"
        assert [parts[0]["text"] for parts in user_parts[1:4]] == [
            "Vision 1", "Vision 2", "Vision 3",
        ]
        replays = [parts[1]["image_url"]["url"].split(",", 1)[1] for parts in user_parts[1:4]]
        assert [Image.open(io.BytesIO(base64.b64decode(data))).size for data in replays] == [
            (66, 33), (68, 34), (70, 35),
        ]
        assert user_parts[-1] == "Describe the last three images"
        async with w.factory() as session:
            replay = await session.scalar(select(DirectorInvocation).where(
                DirectorInvocation.turn_id == followup.turn_id,
            ))
            groups = replay.request_snapshot["history_media"]
            assert [group["turn_id"] for group in groups] == recent_ids
            assert [group["media_parts"][0]["content_hash"] for group in groups] == [
                hashlib.sha256(base64.b64decode(data)).hexdigest() for data in replays
            ]
            assert replay.request_snapshot["egress_admission"]["required_purposes"] == [
                "director_text", "vision_input",
            ]
            assert all(data not in json.dumps(replay.request_snapshot) for data in replays)

    if case in {"history_revoked", "history_egress_revoked"}:
        followup = await accept_followup("Describe the prior image")

        async def prepare_and_revoke(*args):
            frame = await prepare_vision_frame(*args)
            async with w.factory() as session:
                if case == "history_revoked":
                    await SourceUseService(session, actor=actor, project=project).declare(
                        artifact_id=art.id, state="revoked", allowed_uses=[], statement="",
                        request_key="withdraw-history", expected_version=grant.result_version,
                    )
                else:
                    await ProjectDataPolicy(session, actor=actor, project=project).put(
                        expected_revision=0, mode="allowlisted",
                        allowed_destination_revision_ids=[dest.id],
                        allowed_purposes=["director_text"],
                    )
                await session.commit()
            return frame

        monkeypatch.setattr("app.director.history_vision.prepare_vision_frame", prepare_and_revoke)
        result = await execute(w, followup, model=model)
        expected = (
            ("stale", "context_stale") if case == "history_revoked"
            else ("failed", "EGRESS_PURPOSE_NOT_ALLOWED")
        )
        assert (result.status, result.stop_reason) == expected
        assert len(incoming) == 1
        async with w.factory() as session:
            assert await session.scalar(select(DirectorInvocation).where(
                DirectorInvocation.turn_id == followup.turn_id,
            )) is None

    if case == "history_reconnect":
        queued = await accept_followup("Describe the prior image")
        model = replace(model, resolution={
            **model.resolution, "connection_revision_id": str(uuid4()),
            "text_capabilities": {"image_input": False},
        })
        stale = await execute(w, queued, model=model)
        assert (stale.status, stale.stop_reason) == ("stale", "context_stale")
        assert len(incoming) == 1
        text_followup = await accept_followup("Continue on the new text binding")
        assert (await execute(w, text_followup, model=model)).status == "completed"
        assert any(msg["content"] == "请描述" for msg in incoming[-1]["messages"])
        assert all(isinstance(msg["content"], str) for msg in incoming[-1]["messages"])

        model = replace(model, resolution={
            **model.resolution, "connection_revision_id": str(uuid4()),
            "text_capabilities": {"image_input": True},
        })
        async with w.factory() as session:
            await ProjectDataPolicy(session, actor=actor, project=project).put(
                expected_revision=0, mode="allowlisted",
                allowed_destination_revision_ids=[dest.id],
                allowed_purposes=["director_text"],
            )
            await session.commit()
        blocked = await accept_followup("Continue with vision purpose denied")
        assert (await execute(w, blocked, model=model)).status == "completed"
        assert all(isinstance(msg["content"], str) for msg in incoming[-1]["messages"])
        assert all(msg["content"] != "请描述" for msg in incoming[-1]["messages"])
