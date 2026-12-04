"""Persist automatic technical completion evidence on its owning MasterRun."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "20261124_0135"
down_revision = "20261124_0134"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("director_master_runs", sa.Column("delivery_verification", JSONB, nullable=True))


def downgrade() -> None:
    op.drop_column("director_master_runs", "delivery_verification")
