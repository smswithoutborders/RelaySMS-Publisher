# SPDX-License-Identifier: GPL-3.0-only
"""Add token_stats and grant stats:tokens:read to administrators

Revision ID: 022
Revises: 021
Create Date: 2026-12-02 00:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "022"
down_revision: str | None = "021"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Every scope that existed before stats:tokens:read. Credentials holding all of
# them are administrators and get stats:tokens:read.
_PREVIOUS_SCOPES = (
    "stats:publications:read",
    "stats:publications:reasons",
    "gc:read",
    "gc:write",
    "platforms:read",
    "platforms:write",
    "creds:read",
    "creds:write",
    "audit:read",
)


def upgrade() -> None:
    token_stats = op.create_table(
        "token_stats",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("platform_name", sa.String(length=100), nullable=False),
        sa.Column("protocol", sa.String(length=20), nullable=False),
        sa.Column("event", sa.String(length=20), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_token_stats_created_at_id", "token_stats", ["created_at", "id"])
    op.create_index(
        "ix_token_stats_event_created_at", "token_stats", ["event", "created_at"]
    )
    op.create_index(
        "ix_token_stats_platform_name_created_at",
        "token_stats",
        ["platform_name", "created_at"],
    )

    # Tokens already stored count as linked when they were created.
    tokens = sa.table(
        "tokens",
        sa.column("platform", sa.String()),
        sa.column("proto_id", sa.SmallInteger()),
        sa.column("created_at", sa.DateTime()),
    )
    protocol = sa.case(
        (tokens.c.proto_id == 0, "oauth2"),
        (tokens.c.proto_id == 1, "pnba"),
        else_=sa.cast(tokens.c.proto_id, sa.String(20)),
    )
    op.execute(
        token_stats.insert().from_select(
            ["platform_name", "protocol", "event", "created_at"],
            sa.select(
                tokens.c.platform,
                protocol,
                sa.literal("linked"),
                tokens.c.created_at,
            ),
        )
    )

    scopes = sa.table(
        "credential_scopes",
        sa.column("credential_id", sa.Uuid()),
        sa.column("scope", sa.String()),
    )
    administrators = (
        sa.select(scopes.c.credential_id)
        .where(scopes.c.scope.in_(_PREVIOUS_SCOPES))
        .group_by(scopes.c.credential_id)
        .having(sa.func.count() == len(_PREVIOUS_SCOPES))
    )
    op.execute(
        scopes.insert().from_select(
            ["credential_id", "scope"],
            sa.select(
                administrators.subquery().c.credential_id,
                sa.literal("stats:tokens:read"),
            ),
        )
    )


def downgrade() -> None:
    op.execute("DELETE FROM credential_scopes WHERE scope = 'stats:tokens:read'")
    op.drop_table("token_stats")
