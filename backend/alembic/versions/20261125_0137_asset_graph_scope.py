"""Permit asset-scoped production graphs on PostgreSQL.

Revision ID: 20261125_0137
Revises: 20261125_0136
"""

from alembic import op

revision: str = "20261125_0137"
down_revision: str | None = "20261125_0136"
branch_labels: str | None = None
depends_on: str | None = None

_SCOPE_CONSTRAINT = "production_graphs_scope_type_check"
_PREVIOUS_SCOPE = "scope_type IN ('shot','episode','shot_experiment','project')"
_ASSET_SCOPE = "scope_type IN ('shot','episode','shot_experiment','project','asset')"


def upgrade() -> None:
    op.drop_constraint(_SCOPE_CONSTRAINT, "production_graphs", type_="check")
    op.create_check_constraint(_SCOPE_CONSTRAINT, "production_graphs", _ASSET_SCOPE)


def downgrade() -> None:
    # Keep the precheck and replacement atomic against a concurrent graph insert.
    op.execute("LOCK TABLE production_graphs IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM production_graphs WHERE scope_type = 'asset') THEN
                RAISE EXCEPTION 'Cannot downgrade while asset-scoped production graphs exist'
                    USING ERRCODE = 'check_violation';
            END IF;
        END $$
    """)
    op.drop_constraint(_SCOPE_CONSTRAINT, "production_graphs", type_="check")
    op.create_check_constraint(_SCOPE_CONSTRAINT, "production_graphs", _PREVIOUS_SCOPE)
