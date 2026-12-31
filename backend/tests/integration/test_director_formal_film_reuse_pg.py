"""Real PostgreSQL/RLS recheck for the Director's independently formal media."""

from uuid import uuid4

import pytest
from app.assets.models import Shot
from app.assets.source_use import SourceUseService
from app.director.complete_film_plan import CompleteFilmEpisodeInput, freeze_timeline
from app.production.film_port import FilmProduction
from app.production.private_edit_provenance import (
    approved_formal_reuse_grants,
    check_private_render_grants,
)
from app.shared.errors import ValidationAppError
from pg_support import pytestmark as pytestmark
from tests.fixtures.director_http_pg import _agent_scope
from tests.fixtures.director_http_pg import http_agent as http_agent
from tests.fixtures.director_http_pg import http_database as http_database
from tests.unit.test_director_formal_film_reuse import _SCRIPT, _formal, _source


async def test_independent_formal_source_revocation_fences_pending_render_pg(http_agent):
    async with http_agent.factory() as db:
        actor, project = await _agent_scope(http_agent, db)
        shot = await db.get(Shot, http_agent.shot_id)
        media, _, _ = await _formal(db, actor, project, shot, keyframe=True, hash_seed="e")
        episode = CompleteFilmEpisodeInput.model_validate({
            "episode_number": 1, "title": "复用正式镜头", "story_markdown": _SCRIPT,
            "clips": [{"source": _source(shot, media, keyframe=True), "duration_seconds": 2}],
        })
        freeze = await freeze_timeline(
            db, project_id=project.id, actor=actor, film=episode, production=FilmProduction(db),
        )
        [grant] = approval = list(approved_formal_reuse_grants(freeze))
        assert grant.source_revisions and grant.selection.artifact_hash == media.content_hash
        before = await check_private_render_grants(db, project.id, approval)
        assert before[media.id].id == media.id
        await db.commit()

    async with http_agent.factory() as db:
        actor, project = await _agent_scope(http_agent, db)
        await SourceUseService(db, actor=actor, project=project).declare(
            artifact_id=media.id, allowed_uses=["creation"], request_key=uuid4().hex,
            statement="正式采用不代替来源审批；独立事务撤回导出许可。",
        )
        await db.commit()

    async with http_agent.factory() as db:
        actor, project = await _agent_scope(http_agent, db)
        with pytest.raises(ValidationAppError) as blocked:
            await check_private_render_grants(db, project.id, approval)
        assert blocked.value.details["code"] == "SOURCE_USE_BLOCKED"
        with pytest.raises(ValidationAppError) as stale:
            await freeze_timeline(
                db, project_id=project.id, actor=actor, film=episode, production=FilmProduction(db),
            )
        assert stale.value.details["code"] == "SOURCE_USE_BLOCKED"
