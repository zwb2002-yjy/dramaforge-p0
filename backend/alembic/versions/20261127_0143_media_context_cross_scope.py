"""Authorize exact published context without extending cross-project table access."""

from pathlib import Path

import sqlalchemy as sa
from alembic import op

revision = "20261127_0143"
down_revision = "20261127_0142"
branch_labels = None
depends_on = None

_SQL = Path(__file__).resolve().parents[2] / "app/assets/sql"


def _execute_file(name: str) -> None:
    # asyncpg prepares one statement at a time. Split only at explicit file boundaries.
    statements = (_SQL / name).read_text(encoding="utf-8").split("-- statement\n")[1:]
    for statement in statements:
        op.execute(statement.strip())


def _install_production_origins(*, cross_scope: bool) -> None:
    template = "production_origins_v3.sql" if cross_scope else "production_origins_v2.sql"
    query = (
        (_SQL / template)
        .read_text(encoding="utf-8")
        .format(
            root="p_root",
            schema="public.",
            array_each="jsonb_array_elements",
            object_each="jsonb_each",
            json_type="jsonb_typeof",
            length="jsonb_array_length",
            document="jsonb",
            ordinality=" WITH ORDINALITY",
            index="CAST(grant_row.ordinality-1 AS integer)",
            purpose="p_purposes",
            permits_use="r.allowed_uses @> to_jsonb(p_purposes)",
            requires_declaration="coalesce('library_reference'=ANY(p_purposes),false)",
            cross_edge_match="""app.context_source_edge_matches(q.project_id,q.id,q.run_id,
            edge.input_role,edge.source_subject_id,edge.source_project_id,edge.source_revision_id,
            edge.source_access_kind,edge.access_basis,q.selection)""",
            cross_access_current="""app.context_source_access_current(edge.project_id,edge.source_subject_id,
            edge.source_project_id,edge.source_access_kind,edge.access_basis,p_purposes)""",
            cross_logical_match="""app.context_knowledge_only_matches(p.project_id,p.selection,
            p_purposes IS NOT NULL,p_purposes)""",
        )
    )
    op.execute(
        "CREATE OR REPLACE FUNCTION app.production_origins_current("
        "p_root uuid,p_purposes text[]) RETURNS boolean "
        "LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$ "
        "SELECT p_root IS NOT NULL AND (p_purposes IS NULL OR "
        "p_purposes <@ ARRAY['library_reference','creation','export','external_processing']) "
        "AND (" + query + ") $$"
    )


def _install_render_origins(*, cross_scope: bool) -> None:
    cross_edge_match = (
        """app.context_source_edge_matches(r.project_id,r.id,r.run_id,
        u.input_role,u.source_subject_id,u.source_project_id,u.source_revision_id,
        u.source_access_kind,u.access_basis,d.selection)"""
        if cross_scope
        else "false"
    )
    cross_access_current = (
        """app.context_source_access_current(r.project_id,u.source_subject_id,
        u.source_project_id,u.source_access_kind,u.access_basis,ARRAY['creation','export'])"""
        if cross_scope
        else "false"
    )
    query = (
        (_SQL / "render_lineage_v2.sql")
        .read_text(encoding="utf-8")
        .format(
            root="p_root",
            schema="public.",
            length="jsonb_array_length",
            json_type="jsonb_typeof",
            library_allowed="""r.allowed_uses @> '["library_reference"]'::jsonb""",
            array_each="jsonb_array_elements",
            object_each="jsonb_each",
            document="jsonb",
            ordinality=" WITH ORDINALITY",
            index="CAST(grant_row.ordinality-1 AS integer)",
            render_allowed="""current_revision.allowed_uses @> '["creation","export"]'::jsonb""",
            cross_edge_match=cross_edge_match,
            cross_access_current=cross_access_current,
            cross_logical_match=(
                "app.context_knowledge_only_matches(r.project_id,CAST(s.value AS jsonb),"
                "true,ARRAY['creation','export'])"
                if cross_scope
                else "false"
            ),
        )
    )
    op.execute(
        "CREATE OR REPLACE FUNCTION app.pre0140_render_origins_current(p_root uuid) "
        "RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER "
        "SET search_path=pg_catalog,pg_temp AS $$ " + query + " $$"
    )


def upgrade() -> None:
    _execute_file("public_media_context_source_v1.sql")
    _execute_file("cross_context_access_v1.sql")
    _install_production_origins(cross_scope=True)
    _install_render_origins(cross_scope=True)
    _execute_file("lock_project_context_origins_v1.sql")
    _execute_file("cross_context_edge_trigger_v1.sql")


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text("""
        SELECT EXISTS (
          SELECT 1 FROM artifact_source_uses
          WHERE source_access_kind<>'private' AND input_role LIKE 'context:%'
        ) OR EXISTS (
          SELECT 1 FROM node_runs n WHERE
            jsonb_path_exists(n.input_snapshot::jsonb,'$.production_context_source_evidence.sources[*].access.kind')
            OR jsonb_path_exists(n.input_snapshot::jsonb,'$.render_context_source_evidence.grants[*].access.kind')
        ) OR EXISTS (
          SELECT 1 FROM director_master_run_plans p WHERE
            jsonb_path_exists(p.plan_data::jsonb,'$.generation_facts.*.context_sources[*].access.kind')
            OR jsonb_path_exists(p.plan_data::jsonb,'$.render_context_sources[*].access.kind')
        )
    """)
    ):
        raise RuntimeError("CROSS_CONTEXT_SOURCE_EVIDENCE_REQUIRES_ARCHIVE")

    op.execute("DROP TRIGGER validate_cross_context_provenance ON public.artifact_source_uses")
    op.execute("DROP FUNCTION app.validate_cross_context_provenance()")
    op.execute("DROP TRIGGER validate_public_render_provenance ON public.artifact_source_uses")
    op.execute("""CREATE TRIGGER validate_public_render_provenance
        BEFORE INSERT ON public.artifact_source_uses FOR EACH ROW
        EXECUTE FUNCTION app.validate_public_render_provenance()""")
    _install_production_origins(cross_scope=False)
    _install_render_origins(cross_scope=False)
    for signature in (
        "lock_project_context_origins(uuid,uuid,text[])",
        "context_source_access_current(uuid,uuid,uuid,text,jsonb,text[])",
        "context_source_edge_matches(uuid,uuid,uuid,text,uuid,uuid,uuid,text,jsonb,jsonb)",
        "context_logical_knowledge_access(uuid[])",
        "context_knowledge_only_matches(uuid,jsonb,boolean,text[])",
        "context_knowledge_file(uuid,jsonb,uuid,uuid,boolean,text[])",
        "context_knowledge_pins(uuid,jsonb,uuid,boolean,text[])",
        "context_knowledge_pair(uuid,jsonb,boolean)",
        "context_public_origin(uuid,jsonb,boolean)",
        "public_media_context_source(uuid,uuid,uuid,text,text[],boolean)",
        "media_context_public_subjects(uuid[])",
        "media_context_public_artifacts(uuid)",
    ):
        op.execute(f"DROP FUNCTION app.{signature}")
