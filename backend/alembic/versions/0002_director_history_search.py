"""Index existing Director transcripts for bounded memory retrieval."""

import sqlalchemy as sa
from alembic import op

revision = "0002_director_history_search"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_director_messages_content_fts",
        "director_messages",
        [sa.text("to_tsvector('simple'::regconfig, content)")],
        postgresql_using="gin",
    )
    op.create_index(
        "ix_director_messages_content_trgm",
        "director_messages",
        ["content"],
        postgresql_using="gin",
        postgresql_ops={"content": "gin_trgm_ops"},
    )


def downgrade() -> None:
    op.drop_index("ix_director_messages_content_trgm", table_name="director_messages")
    op.drop_index("ix_director_messages_content_fts", table_name="director_messages")
