"""link drafts to the automation rule that created them

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-09 10:00:00
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("drafts", sa.Column("automation_rule_id", sa.Uuid(), nullable=True))
    op.create_foreign_key("fk_drafts_automation_rule_id", "drafts", "automation_rules",
                          ["automation_rule_id"], ["id"])


def downgrade() -> None:
    op.drop_constraint("fk_drafts_automation_rule_id", "drafts", type_="foreignkey")
    op.drop_column("drafts", "automation_rule_id")
