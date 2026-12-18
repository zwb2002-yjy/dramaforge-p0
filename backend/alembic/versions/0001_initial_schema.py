"""Create the installation schema for an empty PostgreSQL database."""

from pathlib import Path

from alembic import op
from sqlalchemy import text

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    context = op.get_context()
    connection = op.get_bind()
    if not context.as_sql:
        occupied = connection.scalar(text("""
            SELECT EXISTS (
              SELECT FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
              WHERE n.nspname IN ('public', 'app', 'director_runtime_checkpoints')
                AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f')
                AND NOT (n.nspname = 'public' AND c.relname = 'alembic_version')
            )
        """))
        if occupied:
            raise RuntimeError("Initial schema requires an empty database")
    schema = Path(__file__).resolve().parents[1] / "sql" / "0001_initial_schema.sql"
    for statement in schema.read_text(encoding="utf-8").split("\n-- next statement\n"):
        if context.as_sql:
            context.impl.static_output(statement.strip())
        else:
            connection.exec_driver_sql(statement)


def downgrade() -> None:
    raise RuntimeError("Restoring a backup is required to remove the installation baseline")
