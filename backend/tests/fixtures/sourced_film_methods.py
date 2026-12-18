"""Synthetic Director input and a scripted upstream; source and plan checks stay real."""

import json

from app.assets.project_files import ProjectFileService
from app.assets.research import CitationInput, ResearchService
from app.assets.research_models import ResearchResultRevision
from app.assets.source_use import SourceUseService
from app.contracts.agent import AgentModelResponse, AgentToolCall
from tests.fixtures.film_narration import seed_narration_still

FACT = "合成修订通知写明：石桥灯会在正月十五举行。"
UNCERTAINTY = "未核对历年活动，不把本次时间说成固定传统。"
VISUAL = "保持桥拱和倒影，用已经许可的静帧。"
SUBTITLE = "正月十五，一起在石桥边看灯。"
STILL = "石桥夜景合成静图"
PRIVATE = "未获模型处理许可的合成静图"
METHODS = (
    "research-source-basis-v1",
    "build-film-story-v1",
    "plan-visual-continuity-v1",
    "plan-cut-delivery-v1",
)
OFFER = {
    "creative_skill_list", "creative_skill_prepare", "creative_skill_run",
    "film_materials_list", "project_delivery_plan_propose",
}
DRAFT = "# Episode 1 — 石桥灯会\n待补资料表述\n## Scene 1 — 石桥 / night\n### Shot 1 — wide"
USES = ["research", "external_processing", "creation", "export"]


async def seed_sourced_film(session, actor, project, store, *, allow_still=True):
    project.work_type = "animation_promo"
    sources = ProjectFileService(session, actor=actor, project_id=project.id, store=store)
    file = await sources.upload(
        filename="合成活动修订.txt", data=FACT.encode(), mime_type="text/plain",
        request_key="sourced-film-upload",
    )
    await sources.extract(file.id)
    fragments, _ = await sources.list_fragments(file.current_extraction_id, limit=1)
    [fragment] = fragments
    await SourceUseService(session, actor=actor, project=project).declare(
        file_revision_id=file.id, allowed_uses=USES, statement="隔离验收的合成活动通知。",
        request_key="sourced-film-research-use",
    )
    receipt = await ResearchService(session, actor=actor, project_id=project.id).create_result(
        kind="summary", body={"text": FACT}, verification="unverified",
        citations=[CitationInput(file_revision_id=file.id, source_fragment_id=fragment.id)],
        request_key="sourced-film-research",
    )
    revision = await session.get(ResearchResultRevision, receipt.revision_id)
    assert revision is not None
    hidden = await seed_narration_still(session, project, actor, store, key="private", name=PRIVATE)
    still = await seed_narration_still(
        session, project, actor, store, key="bridge", name=STILL,
        grant_model_processing=allow_still, color=(30, 61, 93),
    )
    return {
        "file_revision_id": file.id,
        "research": {"result_id": str(receipt.result_id), "revision_id": str(revision.id),
                     "content_hash": revision.content_hash},
        "still": still,
        "hidden": hidden,
    }


def _call(name, arguments=None):
    return AgentModelResponse(tool_calls=[AgentToolCall(
        name=name, call_id=name, arguments=arguments or {},
    )])


def sourced_film_step(messages, offers, *, discussion=False, allow_still=True):
    """Only the fake upstream derives prose; it must use tool-supplied media identities."""
    tool_receipts = {}
    for message in messages:
        if message.role == "tool" and message.tool_call_id and not (
            message.tool_call_id.startswith("source_")
        ):
            tool_receipts[message.tool_call_id] = json.loads(message.content)
    assert all(PRIVATE not in message.content for message in messages)
    if "creative_skill_list" not in tool_receipts:
        assert any(
            message.role == "tool" and FACT in message.content for message in messages
        ), "the approved research must arrive through the real attachment projection"
        return _call("creative_skill_list")

    listed = tool_receipts["creative_skill_list"]
    assert listed["ok"], listed
    registered = [item["skill_key"] for item in listed["data"]["methods"]]
    if discussion:
        assert registered == [METHODS[0]]
        assert offers == OFFER - {"film_materials_list", "project_delivery_plan_propose"}
        return AgentModelResponse(text="仅解释公告，不准备制作。")
    assert (registered, offers) == (list(METHODS), OFFER)
    if "film_materials_list" not in tool_receipts:
        return _call("film_materials_list", {"limit": 6})
    materials = tool_receipts["film_materials_list"]
    assert materials["ok"], materials
    if not allow_still:
        assert materials["data"]["items"] == []
        return AgentModelResponse(text="没有可供这次方案使用的素材，请先选择获准素材。")
    [still] = materials["data"]["items"]
    assert still["name"] == STILL
    if "creative_skill_run" not in tool_receipts:
        return _call("creative_skill_run", {"methods": [
            {"skill_id": METHODS[0], "draft_outputs": {
                "usable_source_facts": FACT, "source_uncertainties": UNCERTAINTY,
            }},
            {"skill_id": METHODS[1], "draft_outputs": {"story_markdown": DRAFT}},
            {"skill_id": METHODS[2], "draft_outputs": {
                "visual_anchors": VISUAL, "reference_requirements": still["name"],
            }},
            {"skill_id": METHODS[3], "draft_outputs": {
                "cut_outline": "单一固定片段，时长：3.25", "subtitle_plan": SUBTITLE,
            }},
        ]})
    produced = tool_receipts["creative_skill_run"]
    assert produced["ok"], produced
    fields = {item["field"]: item["value"] for item in produced["data"]["outputs"]}
    assert not produced["data"]["tools"], "the composed method cannot grant additional tools"
    length = float(fields["cut_outline"].rsplit("：", 1)[-1])
    source = {still["name"]: still["source"]}[fields["reference_requirements"]]
    story = fields["story_markdown"].replace(
        "待补资料表述", f"{fields['usable_source_facts']}\n{fields['source_uncertainties']}",
    )
    return _call("project_delivery_plan_propose", {
        "complete_film": {"title": "石桥灯会", "episodes": [{
            "episode_number": 1, "title": "石桥灯会",
            "story_markdown": f"{story}\nVisual: {fields['visual_anchors']}\nDuration: {length}",
            "clips": [{"source": source, "duration_seconds": length,
                       "subtitle": fields["subtitle_plan"]}],
        }]}, "max_provider_calls": 0,
    })
