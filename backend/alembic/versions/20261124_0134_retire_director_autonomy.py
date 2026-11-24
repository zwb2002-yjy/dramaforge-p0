"""Retain old mode facts and distinguish explicit Director delegation grants."""

import sqlalchemy as sa
from alembic import op

revision = "20261124_0134"
down_revision = "20261124_0133"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column(
        "project_creative_profiles",
        "director_autonomy",
        new_column_name="retired_director_autonomy",
        existing_type=sa.String(16),
        nullable=True,
        server_default=None,
    )
    op.add_column(
        "production_command_authorizations",
        sa.Column(
            "explicit_director_delegation", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )


def downgrade() -> None:
    # An old worker could consume these grants using only the old project mode.
    op.execute("ALTER TABLE production_command_authorizations NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (
                SELECT 1 FROM production_command_authorizations
                WHERE status = 'approved' AND command_key LIKE 'approved:%'
            ) THEN
                RAISE EXCEPTION 'Resolve pending Director delegations before rollback';
            END IF;
        END $$
    """)
    op.drop_column("production_command_authorizations", "explicit_director_delegation")
    op.execute("ALTER TABLE production_command_authorizations FORCE ROW LEVEL SECURITY")

    op.execute("ALTER TABLE project_creative_profiles NO FORCE ROW LEVEL SECURITY")
    op.execute("""
        UPDATE project_creative_profiles SET retired_director_autonomy = 'MANUAL'
        WHERE retired_director_autonomy IS NULL
    """)
    op.alter_column(
        "project_creative_profiles",
        "retired_director_autonomy",
        new_column_name="director_autonomy",
        existing_type=sa.String(16),
        nullable=False,
        server_default="ASSIST",
    )
    op.execute("ALTER TABLE project_creative_profiles FORCE ROW LEVEL SECURITY")
