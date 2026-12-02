# SPDX-License-Identifier: GPL-3.0-only
"""Listing and summarizing rows of a stats table."""

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import InstrumentedAttribute, Session

from publisher.db import pagination
from publisher.db.pagination import Cursor, Page
from publisher.db.types import date_bucket


def list_rows(
    session: Session,
    columns: Sequence[InstrumentedAttribute],
    clauses: Sequence,
    *,
    created_at: InstrumentedAttribute,
    id_column: InstrumentedAttribute,
    limit: int,
    cursor: Cursor | None = None,
) -> Page[dict[str, Any]]:
    """Newest first, paged by (created_at, id)."""
    page = pagination.paginate(
        select(*columns).where(*clauses),
        created_at,
        id_column,
        limit=limit,
        cursor=cursor,
        fetch=lambda stmt: session.execute(stmt).all(),
    )
    return Page(
        items=[row._asdict() for row in page.items],
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
    )


def summarize(
    session: Session,
    groupable: Mapping[str, InstrumentedAttribute],
    clauses: Sequence,
    *,
    group_by: Sequence[str],
    created_at: InstrumentedAttribute,
    interval: str | None = None,
) -> list[dict[str, Any]]:
    """Row counts per group, by period first when interval is set."""
    unknown = [name for name in group_by if name not in groupable]
    if unknown:
        raise ValueError(f"Unsupported group_by column(s): {', '.join(unknown)}")

    columns = [groupable[name].label(name) for name in group_by]
    count = func.count().label("count")
    order_by = [count.desc(), *columns]
    if interval is not None:
        period = date_bucket(interval, created_at).label("period")
        columns.insert(0, period)
        order_by.insert(0, period)
    stmt = (
        select(*columns, count)
        .select_from(created_at.class_)
        .where(*clauses)
        .group_by(*columns)
        .order_by(*order_by)
    )
    return [dict(row) for row in session.execute(stmt).mappings().all()]
