"""Verify declared prompt context in the existing production source closure."""

from pathlib import Path

from alembic import op

revision = "20261127_0141"
down_revision = "20261125_0140"
branch_labels = None
depends_on = None


def _install(version: str) -> None:
    template = Path(__file__).resolve().parents[2] / "app/assets/sql" / version
    query = template.read_text(encoding="utf-8").format(
        root="p_root", schema="public.", array_each="jsonb_array_elements",
        object_each="jsonb_each", json_type="jsonb_typeof", length="jsonb_array_length",
        document="jsonb",
        ordinality=" WITH ORDINALITY", index="CAST(grant_row.ordinality-1 AS integer)",
        purpose="p_purposes",
        permits_use="r.allowed_uses @> to_jsonb(p_purposes)",
        requires_declaration="coalesce('library_reference'=ANY(p_purposes),false)",
    )
    # Keep the existing function, ownership and grants. Scope remains enforced
    # by the original callers; this function still returns one boolean.
    op.execute(
        "CREATE OR REPLACE FUNCTION app.production_origins_current("
        "p_root uuid,p_purposes text[]) RETURNS boolean "
        "LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$ "
        "SELECT p_root IS NOT NULL AND (p_purposes IS NULL OR "
        "p_purposes <@ ARRAY['library_reference','creation','export','external_processing']) "
        "AND (" + query + ") $$"
    )


def upgrade() -> None:
    _install("production_origins_v2.sql")


def downgrade() -> None:
    _install("production_origins_v1.sql")
