"""Workspace generalization — `kind` column ('worktree' | 'bind').

'bind' workspaces wrap a caller-owned host directory (e.g. a Geny
session's workspace) instead of a GAPT-managed git worktree: no clone,
no scaffold, and deletion never removes the directory. Existing rows
backfill to 'worktree' via the server default.

Revision ID: a7c1d9e2b3f4
Revises: e1f2a3b4c5d6
Create Date: 2026-07-15
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "a7c1d9e2b3f4"
down_revision: str | Sequence[str] | None = "e1f2a3b4c5d6"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "workspaces",
        sa.Column(
            "kind",
            sa.String(length=16),
            nullable=False,
            server_default="worktree",
        ),
    )


def downgrade() -> None:
    op.drop_column("workspaces", "kind")
