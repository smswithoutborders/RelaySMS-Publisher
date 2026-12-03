# SPDX-License-Identifier: GPL-3.0-only
"""Tokens linked, revoked and expired over time."""

import datetime
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from sqlalchemy import Index, String
from sqlalchemy.orm import Mapped, Session, mapped_column

from publisher.db import Base, stats
from publisher.db.pagination import Cursor, Page
from publisher.db.types import UTCDateTime, utc_now
from publisher.models.platform_adapter import PROTOCOL_NAMES
from publisher.models.token import Token


class TokenEvent(StrEnum):
    LINKED = "linked"
    REVOKED = "revoked"
    EXPIRED = "expired"


class TokenStats(Base):
    """One row per token stored or deleted."""

    __tablename__ = "token_stats"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    platform_name: Mapped[str] = mapped_column(String(100))
    protocol: Mapped[str] = mapped_column(String(20))
    event: Mapped[str] = mapped_column(String(20))
    created_at: Mapped[datetime.datetime] = mapped_column(UTCDateTime, default=utc_now)

    # (created_at, id) serves keyset pagination, with id breaking timestamp ties.
    __table_args__ = (
        Index("ix_token_stats_created_at_id", "created_at", "id"),
        Index("ix_token_stats_event_created_at", "event", "created_at"),
        Index("ix_token_stats_platform_name_created_at", "platform_name", "created_at"),
    )


LIST_COLUMNS = (
    TokenStats.id,
    TokenStats.platform_name,
    TokenStats.protocol,
    TokenStats.event,
    TokenStats.created_at,
)

GROUPABLE_COLUMNS = {
    "event": TokenStats.event,
    "platform_name": TokenStats.platform_name,
    "protocol": TokenStats.protocol,
}


def record(session: Session, event: TokenEvent, token: Token) -> None:
    session.add(
        TokenStats(
            platform_name=token.platform,
            protocol=PROTOCOL_NAMES[token.proto_id],
            event=event,
        )
    )


@dataclass(frozen=True)
class StatsFilters:
    event: tuple[str, ...] = ()
    platform_name: tuple[str, ...] = ()
    protocol: tuple[str, ...] = ()
    since: datetime.datetime | None = None
    until: datetime.datetime | None = None


def _filter_clauses(filters: StatsFilters) -> list:
    clauses = [
        getattr(TokenStats, name).in_(values)
        for name in ("event", "platform_name", "protocol")
        if (values := getattr(filters, name))
    ]
    if filters.since is not None:
        clauses.append(TokenStats.created_at >= filters.since)
    if filters.until is not None:
        clauses.append(TokenStats.created_at < filters.until)
    return clauses


def list_stats(
    session: Session,
    *,
    filters: StatsFilters,
    limit: int,
    cursor: Cursor | None = None,
) -> Page[dict[str, Any]]:
    return stats.list_rows(
        session,
        LIST_COLUMNS,
        _filter_clauses(filters),
        created_at=TokenStats.created_at,
        id_column=TokenStats.id,
        limit=limit,
        cursor=cursor,
    )


def summarize(
    session: Session,
    *,
    group_by: Sequence[str],
    filters: StatsFilters,
    interval: str | None = None,
) -> list[dict[str, Any]]:
    return stats.summarize(
        session,
        GROUPABLE_COLUMNS,
        _filter_clauses(filters),
        group_by=group_by,
        created_at=TokenStats.created_at,
        interval=interval,
    )
