"""Require verified production source closure at the existing public read boundaries."""

from pathlib import Path

from alembic import op

revision = "20261125_0140"
down_revision = "20261125_0139"
branch_labels = None
depends_on = None

_READS = (
    (
        "public_item_content",
        "p_publication uuid,p_item uuid,p_project uuid,p_link uuid",
        "object_key varchar,mime_type varchar,byte_size bigint,content_hash varchar",
        "p_publication,p_item,p_project,p_link",
        "(SELECT i.artifact_id FROM public.public_asset_publication_items i WHERE i.id=p_item)",
        "ARRAY['library_reference']",
    ),
    (
        "public_edit_media",
        "p_project uuid,p_link uuid,p_publication uuid,p_item uuid,p_purpose text",
        "id uuid,project_id uuid,artifact_type varchar,storage_state varchar,content_hash varchar,"
        "mime_type varchar,object_key varchar,byte_size bigint",
        "p_project,p_link,p_publication,p_item,p_purpose",
        "m.id",
        "ARRAY['library_reference',p_purpose]",
    ),
)
_REFERENCE_READ = "app.artifact_reference_for_token(text)"
_PREVIOUS_REFERENCE_READ = "app.pre0140_artifact_reference_for_token(text)"
_REFERENCE_ROLES = "dramaforge,dramaforge_app"


def _set_read_guards(*, production: bool) -> None:
    for name, params, result, args, root, purpose in _READS:
        checks = f"app.render_origins_current({root})"
        if production:
            checks = (
                f"app.pre0140_render_origins_current({root}) "
                f"AND app.production_origins_current({root},{purpose})"
            )
        op.execute(
            f"CREATE OR REPLACE FUNCTION app.{name}({params}) RETURNS TABLE({result}) "
            "LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$ "
            f"SELECT m.* FROM app.pre0129_{name}({args}) m WHERE {checks} $$"
        )


def _install_reference_source_guard() -> None:
    op.execute(f"ALTER FUNCTION {_REFERENCE_READ} RENAME TO pre0140_artifact_reference_for_token")
    op.execute(f"REVOKE ALL ON FUNCTION {_PREVIOUS_REFERENCE_READ} FROM PUBLIC,{_REFERENCE_ROLES}")
    op.execute("""CREATE FUNCTION app.artifact_reference_for_token(p_token_hash text)
        RETURNS TABLE(artifact_id uuid,project_id uuid,object_key text,mime_type varchar,
                      content_hash varchar,expires_at timestamptz,publication_id uuid,
                      publication_item_id uuid,public_asset_link_id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        SELECT m.* FROM app.pre0140_artifact_reference_for_token(p_token_hash) m
        WHERE app.production_origins_current(m.artifact_id,
            CASE WHEN m.publication_id IS NULL THEN ARRAY['creation','external_processing']
                 ELSE ARRAY['creation','external_processing','library_reference'] END)
        $$""")
    op.execute(f"REVOKE ALL ON FUNCTION {_REFERENCE_READ} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_REFERENCE_READ} TO {_REFERENCE_ROLES}")


def upgrade() -> None:
    template = (
        Path(__file__).resolve().parents[2] / "app/assets/sql/production_origins_v1.sql"
    )
    query = template.read_text(encoding="utf-8").format(
        root="p_root", schema="public.", array_each="jsonb_array_elements",
        object_each="jsonb_each", json_type="jsonb_typeof", length="jsonb_array_length",
        document="jsonb",
        ordinality=" WITH ORDINALITY", index="CAST(grant_row.ordinality-1 AS integer)",
        purpose="p_purposes",
        permits_use="r.allowed_uses @> to_jsonb(p_purposes)",
        requires_declaration="coalesce('library_reference'=ANY(p_purposes),false)",
    )
    op.execute(
        "CREATE FUNCTION app.production_origins_current(p_root uuid,p_purposes text[]) RETURNS boolean "
        "LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$ "
        "SELECT p_root IS NOT NULL AND (p_purposes IS NULL OR "
        "p_purposes <@ ARRAY['library_reference','creation','export','external_processing']) "
        "AND (" + query + ") $$"
    )
    op.execute(
        "REVOKE ALL ON FUNCTION app.production_origins_current(uuid,text[]) "
        "FROM PUBLIC,dramaforge_app,dramaforge"
    )
    op.execute(
        "ALTER FUNCTION app.render_origins_current(uuid) RENAME TO pre0140_render_origins_current"
    )
    op.execute("""CREATE FUNCTION app.render_origins_current(p_root uuid)
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        SELECT app.pre0140_render_origins_current(p_root)
               AND app.production_origins_current(p_root,NULL)
        $$""")
    op.execute("REVOKE ALL ON FUNCTION app.render_origins_current(uuid) FROM PUBLIC")
    op.execute("""CREATE FUNCTION app.project_production_origins(
          p_project uuid,p_artifact uuid,p_purposes text[],p_check_render boolean)
        RETURNS boolean LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        SELECT EXISTS(SELECT 1 FROM public.artifacts a JOIN public.projects p ON p.id=a.project_id
          JOIN public.workspaces w ON w.id=p.workspace_id
          WHERE a.id=p_artifact AND a.project_id=p_project AND p_project=app.current_project_id()
            AND w.owner_user_id=app.current_user_id() AND w.id=app.current_workspace_id()
            AND app.production_origins_current(a.id,p_purposes)
            AND (NOT p_check_render OR app.pre0140_render_origins_current(a.id)))
        $$""")
    signature = "app.project_production_origins(uuid,uuid,text[],boolean)"
    op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO dramaforge_app")
    _set_read_guards(production=True)
    _install_reference_source_guard()


def downgrade() -> None:
    op.execute("LOCK TABLE public.artifact_reference_tokens IN ACCESS EXCLUSIVE MODE")
    op.execute("""DO $$ BEGIN
        IF EXISTS (SELECT 1 FROM public.artifact_reference_tokens WHERE expires_at>now()) THEN
            RAISE EXCEPTION 'PRODUCTION_REFERENCE_EVIDENCE_REQUIRES_EXPIRY';
        END IF;
    END $$""")
    op.execute(f"DROP FUNCTION {_REFERENCE_READ}")
    op.execute(f"ALTER FUNCTION {_PREVIOUS_REFERENCE_READ} RENAME TO artifact_reference_for_token")
    op.execute(f"GRANT EXECUTE ON FUNCTION {_REFERENCE_READ} TO {_REFERENCE_ROLES}")
    op.execute("DROP FUNCTION app.project_production_origins(uuid,uuid,text[],boolean)")
    _set_read_guards(production=False)
    op.execute("DROP FUNCTION app.render_origins_current(uuid)")
    op.execute("ALTER FUNCTION app.pre0140_render_origins_current(uuid) RENAME TO render_origins_current")
    op.execute("DROP FUNCTION app.production_origins_current(uuid,text[])")
