"""Verify local film context and its output source edges through the existing render gate."""

from pathlib import Path

from alembic import op

revision = "20261127_0142"
down_revision = "20261127_0141"
branch_labels = None
depends_on = None


def _install(*, with_context: bool) -> None:
    templates = Path(__file__).resolve().parents[2] / "app/assets/sql"
    template = "render_lineage_v2.sql" if with_context else "render_lineage_v1.sql"
    query = (templates / template).read_text(encoding="utf-8").format(
        root="p_root", schema="public.", length="jsonb_array_length",
        json_type="jsonb_typeof",
        library_allowed="""r.allowed_uses @> '["library_reference"]'::jsonb""",
        array_each="jsonb_array_elements", object_each="jsonb_each", document="jsonb",
        ordinality=" WITH ORDINALITY", index="CAST(grant_row.ordinality-1 AS integer)",
        render_allowed="""current_revision.allowed_uses @> '["creation","export"]'::jsonb""",
        cross_edge_match="false", cross_access_current="false", cross_logical_match="false",
    )
    # Existing wrappers retain their owner, ACL and protected function identity.
    op.execute(
        "CREATE OR REPLACE FUNCTION app.pre0140_render_origins_current(p_root uuid) "
        "RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER "
        "SET search_path=pg_catalog,pg_temp AS $$ " + query + " $$"
    )


def upgrade() -> None:
    _install(with_context=True)


def downgrade() -> None:
    _install(with_context=False)
