# SPDX-License-Identifier: GPL-3.0-only

import dataclasses
import datetime

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Security,
)
from sqlalchemy.orm import Session

from publisher.api.rest.v1.auth import AuthContext, authorize, require_scopes
from publisher.api.rest.v1.errors import PAGE_QUERY_ERRORS, error_responses
from publisher.api.rest.v1.params import (
    FilterValue,
    TraceIdValue,
    check_time_range,
    filter_list_query,
    page_link,
)
from publisher.api.rest.v1.schemas import (
    LinkedTokens,
    LinkedTokensGroup,
    PublicationStatsPage,
    StatsGroupBy,
    StatsInterval,
    StatsSummary,
    StatsSummaryGroup,
    TokenStatsGroupBy,
    TokenStatsPage,
)
from publisher.config import TraceLinksConfig
from publisher.db import get_db, pagination
from publisher.db.types import as_utc, utc_now
from publisher.models import publication_stats, token, token_stats
from publisher.models.credential import Scope

router = APIRouter(prefix="/stats", tags=["Stats"])

STATS_SUMMARY_DEFAULT_WINDOW = datetime.timedelta(days=30)

trace_links = TraceLinksConfig.get()


def _trace_link(template: str | None, trace_id: str) -> str | None:
    return template.replace("{trace_id}", trace_id) if template else None


def _summary_range(
    since: datetime.datetime | None, until: datetime.datetime | None
) -> tuple[datetime.datetime, datetime.datetime]:
    until = until or utc_now()
    since = since or until - STATS_SUMMARY_DEFAULT_WINDOW
    if since >= until:
        raise HTTPException(status_code=400, detail="'since' must be before 'until'.")
    return since, until


def stats_filters(
    status: tuple[FilterValue, ...] = filter_list_query(
        "Filter by any of these statuses"
    ),
    platform_name: tuple[FilterValue, ...] = filter_list_query(
        "Filter by any of these platform names"
    ),
    protocol: tuple[FilterValue, ...] = filter_list_query(
        "Filter by any of these ingestion protocols"
    ),
    country_code: tuple[FilterValue, ...] = filter_list_query(
        "Filter by any of these ISO country codes"
    ),
    exclude_country_code: tuple[FilterValue, ...] = filter_list_query(
        "Leave out these ISO country codes. Rows with no country are kept"
    ),
    trace_id: tuple[TraceIdValue, ...] = filter_list_query(
        "Filter by any of these trace IDs. Needs stats:publications:reasons"
    ),
    since: datetime.datetime | None = Query(
        None,
        description="Created at or after (ISO-8601, UTC if no offset)",
    ),
    until: datetime.datetime | None = Query(
        None,
        description="Created before (ISO-8601, UTC if no offset)",
    ),
) -> publication_stats.StatsFilters:
    since, until = check_time_range(since, until)
    return publication_stats.StatsFilters(
        status=status,
        platform_name=platform_name,
        protocol=protocol,
        country_code=tuple(code.upper() for code in country_code),
        exclude_country_code=tuple(code.upper() for code in exclude_country_code),
        trace_id=trace_id,
        since=since,
        until=until,
    )


@router.get(
    "/publications",
    response_model=PublicationStatsPage,
    summary="List publications",
    responses=error_responses(
        PAGE_QUERY_ERRORS,
        {403: "Also when filtering by trace_id without stats:publications:reasons."},
    ),
)
def list_publication_stats(
    request: Request,
    context: AuthContext = Security(authorize, scopes=[Scope.STATS_PUBLICATIONS_READ]),
    filters: publication_stats.StatsFilters = Depends(stats_filters),
    limit: int = Query(50, ge=1, le=200, description="Page size"),
    cursor: str | None = Query(
        None, max_length=512, description="Set by the next and prev links"
    ),
    db: Session = Depends(get_db),
) -> PublicationStatsPage:
    """Newest first. Scope: stats:publications:read.

    `failure_reason` and the trace fields are null without stats:publications:reasons.
    """
    if filters.trace_id:
        require_scopes(context, Scope.STATS_PUBLICATIONS_REASONS)
    decoded_cursor = pagination.decode_cursor(cursor) if cursor else None

    page = publication_stats.list_stats(
        db, filters=filters, limit=limit, cursor=decoded_cursor
    )
    result = PublicationStatsPage.model_validate(
        {
            "data": page.items,
            "next": page_link(request, page.next_cursor),
            "prev": page_link(request, page.prev_cursor),
        }
    )
    can_see_reasons = Scope.STATS_PUBLICATIONS_REASONS in context.credential.scopes
    for item in result.data:
        if not can_see_reasons:
            item.failure_reason = item.trace_id = None
        elif item.trace_id:
            item.trace_url = _trace_link(trace_links.trace_url_template, item.trace_id)
            item.trace_logs_url = _trace_link(
                trace_links.logs_url_template, item.trace_id
            )
    return result


@router.get(
    "/publications/summary",
    response_model=StatsSummary,
    summary="Summarize publications",
    responses=error_responses(
        {
            400: "'since' isn't before 'until'.",
            403: "Also when grouping by failure_reason or filtering by trace_id "
            "without stats:publications:reasons.",
        }
    ),
)
def summarize_publication_stats(
    context: AuthContext = Security(authorize, scopes=[Scope.STATS_PUBLICATIONS_READ]),
    filters: publication_stats.StatsFilters = Depends(stats_filters),
    group_by: list[StatsGroupBy] = Query(
        [StatsGroupBy.status],
        description="Columns to group by. Repeatable.",
    ),
    interval: StatsInterval | None = Query(
        None, description="Also group by period start, in UTC. Weeks start Monday."
    ),
    db: Session = Depends(get_db),
) -> StatsSummary:
    """Counts per group (last 30 days by default). Scope: stats:publications:read.

    Grouping by `failure_reason` also needs stats:publications:reasons. Groups sort by
    period, then count, highest first. Periods with no rows are left out.
    """
    columns = list(dict.fromkeys(item.value for item in group_by))
    if "failure_reason" in columns or filters.trace_id:
        require_scopes(context, Scope.STATS_PUBLICATIONS_REASONS)
    unit = interval.value if interval else None
    since, until = _summary_range(filters.since, filters.until)

    groups = publication_stats.summarize(
        db,
        group_by=columns,
        filters=dataclasses.replace(filters, since=since, until=until),
        interval=unit,
    )
    return StatsSummary(
        since=since,
        until=until,
        interval=interval,
        total=sum(group["count"] for group in groups),
        groups=[StatsSummaryGroup.model_validate(g) for g in groups],
    )


def token_filters(
    event: tuple[FilterValue, ...] = filter_list_query("Filter by any of these events"),
    platform_name: tuple[FilterValue, ...] = filter_list_query(
        "Filter by any of these platform names"
    ),
    protocol: tuple[FilterValue, ...] = filter_list_query(
        "Filter by any of these protocols, such as oauth2"
    ),
    since: datetime.datetime | None = Query(
        None,
        description="Created at or after (ISO-8601, UTC if no offset)",
    ),
    until: datetime.datetime | None = Query(
        None,
        description="Created before (ISO-8601, UTC if no offset)",
    ),
) -> token_stats.StatsFilters:
    since, until = check_time_range(since, until)
    return token_stats.StatsFilters(
        event=event,
        platform_name=platform_name,
        protocol=protocol,
        since=since,
        until=until,
    )


@router.get(
    "/tokens",
    response_model=TokenStatsPage,
    summary="List token events",
    responses=error_responses(PAGE_QUERY_ERRORS),
)
def list_token_stats(
    request: Request,
    _: AuthContext = Security(authorize, scopes=[Scope.STATS_TOKENS_READ]),
    filters: token_stats.StatsFilters = Depends(token_filters),
    limit: int = Query(50, ge=1, le=200, description="Page size"),
    cursor: str | None = Query(
        None, max_length=512, description="Set by the next and prev links"
    ),
    db: Session = Depends(get_db),
) -> TokenStatsPage:
    """Tokens linked, revoked or expired, newest first. Scope: stats:tokens:read."""
    decoded_cursor = pagination.decode_cursor(cursor) if cursor else None
    page = token_stats.list_stats(
        db, filters=filters, limit=limit, cursor=decoded_cursor
    )
    return TokenStatsPage.model_validate(
        {
            "data": page.items,
            "next": page_link(request, page.next_cursor),
            "prev": page_link(request, page.prev_cursor),
        }
    )


@router.get(
    "/tokens/summary",
    response_model=StatsSummary,
    summary="Summarize token events",
    responses=error_responses({400: "'since' isn't before 'until'."}),
)
def summarize_token_stats(
    _: AuthContext = Security(authorize, scopes=[Scope.STATS_TOKENS_READ]),
    filters: token_stats.StatsFilters = Depends(token_filters),
    group_by: list[TokenStatsGroupBy] = Query(
        [TokenStatsGroupBy.event],
        description="Columns to group by. Repeatable.",
    ),
    interval: StatsInterval | None = Query(
        None, description="Also group by period start, in UTC. Weeks start Monday."
    ),
    db: Session = Depends(get_db),
) -> StatsSummary:
    """Counts per group (last 30 days by default). Scope: stats:tokens:read.

    Groups sort by period, then count, highest first. Periods with no rows are left out.
    """
    since, until = _summary_range(filters.since, filters.until)
    groups = token_stats.summarize(
        db,
        group_by=list(dict.fromkeys(item.value for item in group_by)),
        filters=dataclasses.replace(filters, since=since, until=until),
        interval=interval.value if interval else None,
    )
    return StatsSummary(
        since=since,
        until=until,
        interval=interval,
        total=sum(group["count"] for group in groups),
        groups=[StatsSummaryGroup.model_validate(g) for g in groups],
    )


@router.get(
    "/tokens/linked", response_model=LinkedTokens, summary="Count linked tokens"
)
def count_linked_tokens(
    _: AuthContext = Security(authorize, scopes=[Scope.STATS_TOKENS_READ]),
    active_since: datetime.datetime | None = Query(
        None,
        description="Tokens used at or after this count as active (ISO-8601, UTC if "
        "no offset). Defaults to 30 days ago.",
    ),
    db: Session = Depends(get_db),
) -> LinkedTokens:
    """Tokens stored now, per platform and protocol. Scope: stats:tokens:read."""
    active_since = as_utc(active_since) or utc_now() - STATS_SUMMARY_DEFAULT_WINDOW
    groups = token.count_linked(db, active_since)
    return LinkedTokens(
        active_since=active_since,
        linked=sum(group["linked"] for group in groups),
        active=sum(group["active"] for group in groups),
        groups=[LinkedTokensGroup.model_validate(g) for g in groups],
    )
