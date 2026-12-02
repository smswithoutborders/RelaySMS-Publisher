# SPDX-License-Identifier: GPL-3.0-only

import datetime

import pytest

from publisher.api.rest.v1 import stats
from publisher.api.rest.v1.schemas import StatsGroupBy, StatsInterval, TokenStatsGroupBy
from publisher.db import get_session
from publisher.db.pagination import encode_cursor
from publisher.db.types import DATE_BUCKET_UNITS, utc_now
from publisher.models import token_stats
from publisher.models.platform_adapter import OAUTH2, PNBA
from publisher.models.publication_stats import GROUPABLE_COLUMNS, PublicationStats
from publisher.models.token_hash import TokenHash
from tests.helpers import USERNAME, basic_auth, create_credential, link_account, login

pytestmark = pytest.mark.usefixtures("test_db", "fast_hasher")

BASE_TIME = datetime.datetime(2026, 9, 1, 12, 0, 0)


def _seed(rows, model=PublicationStats):
    with get_session() as db:
        db.add_all(model(**row) for row in rows)


@pytest.fixture
def seeded():
    # Pairs share a timestamp to exercise the id tie-breaker.
    rows = []
    for n in range(25):
        failed = n % 3 == 0
        rows.append(
            dict(
                platform_name="gmail" if n % 2 else "telegram",
                protocol="sms" if n % 2 else "https",
                status="failed" if failed else "published",
                country_code="CM" if n % 4 else "NG",
                failure_reason="token_expired" if failed else None,
                created_at=BASE_TIME + datetime.timedelta(minutes=n // 2),
            )
        )
    _seed(rows)
    return rows


def _follow(client, url, direction, **kwargs):
    pages = []
    while url:
        response = client.get(url, **kwargs)
        assert response.status_code == 200, response.text
        pages.append(response.json())
        url = pages[-1][direction]
    return pages


@pytest.fixture
def authed_client(client, password):
    client.headers.update(basic_auth(USERNAME, password))
    return client


@pytest.mark.parametrize(
    "url", ["/v1/stats/publications", "/v1/stats/publications/summary"]
)
def test_stats_require_auth(client, seeded, url):
    response = client.get(url)

    assert response.status_code == 401
    assert "www-authenticate" not in response.headers


@pytest.mark.parametrize("auth", ["basic", "session"])
def test_list_includes_failure_reason(client, seeded, password, auth):
    headers = {}
    if auth == "basic":
        headers = basic_auth(USERNAME, password)
    else:
        login(client, password)

    response = client.get(
        "/v1/stats/publications", params={"status": "failed"}, headers=headers
    )

    assert response.status_code == 200
    items = response.json()["data"]
    assert items and all(item["failure_reason"] == "token_expired" for item in items)
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize(
    "headers",
    [
        basic_auth(USERNAME, "wrong-password"),
        {"Authorization": "Bearer abc"},
        {"Authorization": "Basic not-base64!"},
    ],
    ids=["wrong-password", "bearer", "malformed-basic"],
)
def test_bad_credentials_are_rejected(client, seeded, headers):
    response = client.get("/v1/stats/publications", headers=headers)

    assert response.status_code == 401
    assert "data" not in response.json()


def test_invalid_session_cookie_is_rejected_and_cleared(client, seeded):
    response = client.get(
        "/v1/stats/publications", headers={"Cookie": "relaysms_session=bogus"}
    )

    assert response.status_code == 401
    assert "relaysms_session=" in response.headers["set-cookie"]


def _scoped_headers(*scopes):
    return basic_auth("scoped", create_credential("scoped", scopes))


def test_stats_without_reasons_scope_hides_failure_reason(client, seeded):
    response = client.get(
        "/v1/stats/publications",
        params={"status": "failed"},
        headers=_scoped_headers("stats:publications:read"),
    )

    assert response.status_code == 200
    items = response.json()["data"]
    assert items and all(item["failure_reason"] is None for item in items)


TRACE_ID = "ab" * 16
REASONS = ("stats:publications:read", "stats:publications:reasons")


@pytest.fixture
def traced(set_config):
    _seed(
        [
            dict(status="failed", failure_reason="adapter_upstream", trace_id=TRACE_ID),
            dict(status="published", trace_id="cd" * 16),
            dict(status="published"),
        ]
    )
    set_config(
        stats,
        "trace_links",
        trace_url_template="https://s.example/trace/{trace_id}",
        logs_url_template="https://s.example/logs?q={trace_id}",
    )


def _traced_item(client, headers):
    response = client.get(
        "/v1/stats/publications", params={"status": "failed"}, headers=headers
    )
    assert response.status_code == 200, response.text
    item = response.json()["data"][0]
    return item["trace_id"], item["trace_url"], item["trace_logs_url"]


def test_list_includes_trace_id_and_links_with_reasons_scope(client, traced):
    assert _traced_item(client, _scoped_headers(*REASONS)) == (
        TRACE_ID,
        f"https://s.example/trace/{TRACE_ID}",
        f"https://s.example/logs?q={TRACE_ID}",
    )


def test_trace_links_are_null_without_templates(client, traced, set_config):
    set_config(stats, "trace_links", trace_url_template=None, logs_url_template=None)

    assert _traced_item(client, _scoped_headers(*REASONS)) == (TRACE_ID, None, None)


def test_stats_without_reasons_scope_hides_trace_fields(client, traced):
    headers = _scoped_headers("stats:publications:read")

    assert _traced_item(client, headers) == (None, None, None)


def test_filter_by_trace_id_ignores_case(client, traced):
    response = client.get(
        "/v1/stats/publications",
        params={"trace_id": TRACE_ID.upper()},
        headers=_scoped_headers(*REASONS),
    )

    assert response.status_code == 200, response.text
    assert [item["trace_id"] for item in response.json()["data"]] == [TRACE_ID]


def test_summary_filters_by_trace_id(client, traced):
    response = client.get(
        "/v1/stats/publications/summary",
        params={"trace_id": TRACE_ID},
        headers=_scoped_headers(*REASONS),
    )

    assert response.status_code == 200, response.text
    assert response.json()["total"] == 1


@pytest.mark.parametrize(
    "url", ["/v1/stats/publications", "/v1/stats/publications/summary"]
)
def test_filter_by_trace_id_needs_reasons_scope(client, traced, url):
    response = client.get(
        url,
        params={"trace_id": TRACE_ID},
        headers=_scoped_headers("stats:publications:read"),
    )

    assert response.status_code == 403
    assert response.json()["error"] == "Missing scope: stats:publications:reasons."


def test_filter_rejects_a_malformed_trace_id(client):
    response = client.get(
        "/v1/stats/publications",
        params={"trace_id": "not-a-trace"},
        headers=_scoped_headers(*REASONS),
    )

    assert response.status_code == 422


def test_summary_by_failure_reason_needs_reasons_scope(client, seeded):
    headers = _scoped_headers("stats:publications:read")
    url = "/v1/stats/publications/summary"

    denied = client.get(url, params={"group_by": "failure_reason"}, headers=headers)
    allowed = client.get(url, params={"group_by": "status"}, headers=headers)

    assert denied.status_code == 403
    assert denied.json()["error"] == "Missing scope: stats:publications:reasons."
    assert allowed.status_code == 200


@pytest.mark.parametrize(
    "url", ["/v1/stats/publications", "/v1/stats/publications/summary"]
)
def test_stats_need_read_scope(client, seeded, url):
    response = client.get(url, headers=_scoped_headers("gc:read"))

    assert response.status_code == 403
    assert response.json()["error"] == "Missing scope: stats:publications:read."


def test_scope_changes_apply_to_existing_sessions(client, seeded):
    from publisher import credentials

    login(
        client,
        create_credential("scoped", ["stats:publications:read"]),
        username="scoped",
    )
    assert client.get("/v1/stats/publications").status_code == 200

    with get_session() as db:
        credentials.update(
            db, credentials.get_or_raise(db, "scoped"), scopes=["gc:read"]
        )

    assert client.get("/v1/stats/publications").status_code == 403


def test_forward_paging_visits_every_row_once_in_order(authed_client, seeded):
    pages = _follow(authed_client, "/v1/stats/publications?limit=4", "next")

    ids = [item["id"] for page in pages for item in page["data"]]
    assert len(ids) == len(seeded) == len(set(ids))
    keys = [(item["created_at"], item["id"]) for page in pages for item in page["data"]]
    assert keys == sorted(keys, reverse=True)
    assert pages[0]["prev"] is None
    assert pages[-1]["next"] is None


def test_backward_paging_returns_the_same_pages(authed_client, seeded):
    forward = _follow(authed_client, "/v1/stats/publications?limit=4", "next")
    backward = _follow(authed_client, forward[-1]["prev"], "prev")

    def as_ids(pages):
        return [[item["id"] for item in p["data"]] for p in pages]

    assert as_ids(reversed(backward)) == as_ids(forward[:-1])
    assert all(page["next"] for page in backward)


def test_links_keep_filters_and_limit(authed_client, seeded):
    url = "/v1/stats/publications?status=failed&platform_name=telegram&limit=2"
    pages = _follow(authed_client, url, "next")

    assert len(pages) > 1
    assert all(len(page["data"]) <= 2 for page in pages)
    assert all(
        item["status"] == "failed" and item["platform_name"] == "telegram"
        for page in pages
        for item in page["data"]
    )
    assert pages[0]["next"].startswith("https://testserver/v1/stats/publications?")


def test_filters_and_time_range(authed_client, seeded):
    response = authed_client.get(
        "/v1/stats/publications",
        params={
            "platform_name": "gmail",
            "protocol": "sms",
            "country_code": "CM",
            "since": "2026-09-01T12:02:00Z",
            "until": "2026-09-01T13:08:00+01:00",
            "limit": 200,
        },
    )

    assert response.status_code == 200
    expected = {
        n
        for n, row in enumerate(seeded, start=1)
        if row["platform_name"] == "gmail"
        and row["protocol"] == "sms"
        and row["country_code"] == "CM"
        and BASE_TIME + datetime.timedelta(minutes=2)
        <= row["created_at"]
        < BASE_TIME + datetime.timedelta(minutes=8)
    }
    assert expected
    assert {item["id"] for item in response.json()["data"]} == expected


def test_repeated_filters_match_any_value(authed_client, seeded):
    extra = [dict(seeded[1], status="rejected"), dict(seeded[1], country_code="GH")]
    _seed(extra)
    rows = seeded + extra

    response = authed_client.get(
        "/v1/stats/publications",
        params={"status": ["failed", "published"], "country_code": ["cm", "GH"]},
    )

    assert response.status_code == 200
    expected = {
        n
        for n, row in enumerate(rows, start=1)
        if row["status"] in ("failed", "published")
        and row["country_code"] in ("CM", "GH")
    }
    assert {item["id"] for item in response.json()["data"]} == expected


def test_exclude_country_code_keeps_rows_without_a_country(authed_client):
    _seed(
        dict(
            platform_name="gmail",
            protocol="sms",
            status="published",
            country_code=country,
            created_at=BASE_TIME,
        )
        for country in ("CM", "NG", "GH", None)
    )

    response = authed_client.get(
        "/v1/stats/publications", params={"exclude_country_code": ["ng", "GH"]}
    )

    assert response.status_code == 200
    rows = response.json()["data"]
    assert {row["country_code"] for row in rows} == {"CM", None}


@pytest.mark.parametrize("count, status", [(50, 200), (51, 422)])
def test_filter_values_are_capped_at_50(authed_client, count, status):
    response = authed_client.get(
        "/v1/stats/publications", params={"country_code": ["CM"] * count}
    )

    assert response.status_code == status


@pytest.mark.parametrize(
    "params, status",
    [
        ({"cursor": encode_cursor(BASE_TIME, 1, "next")[:-3] + "!!!"}, 400),
        ({"since": "2026-09-02T00:00:00Z", "until": "2026-09-01T00:00:00Z"}, 400),
    ],
)
def test_bad_cursor_or_reversed_range_is_400(authed_client, seeded, params, status):
    assert (
        authed_client.get("/v1/stats/publications", params=params).status_code == status
    )


def test_summary_counts_by_status(authed_client, seeded):
    response = authed_client.get(
        "/v1/stats/publications/summary",
        params={"since": "2026-09-01T00:00:00Z", "until": "2026-09-02T00:00:00Z"},
    )

    assert response.status_code == 200
    body = response.json()
    failed = sum(1 for row in seeded if row["status"] == "failed")
    assert body["total"] == len(seeded)
    assert {g["status"]: g["count"] for g in body["groups"]} == {
        "failed": failed,
        "published": len(seeded) - failed,
    }
    assert body["interval"] is None
    assert all("period" not in group for group in body["groups"])


def test_summary_groups_by_failure_reason(authed_client, seeded):
    response = authed_client.get(
        "/v1/stats/publications/summary",
        params={
            "group_by": "failure_reason",
            "since": "2026-09-01T00:00:00Z",
            "until": "2026-09-02T00:00:00Z",
        },
    )

    assert response.status_code == 200
    assert {g["failure_reason"] for g in response.json()["groups"]} == {
        "token_expired",
        None,
    }


def test_summary_defaults_to_last_30_days(authed_client):
    now = utc_now()
    _seed(
        [
            dict(status="published", created_at=now - datetime.timedelta(days=1)),
            dict(status="published", created_at=now - datetime.timedelta(days=45)),
        ],
    )

    body = authed_client.get("/v1/stats/publications/summary").json()

    assert body["total"] == 1
    since = datetime.datetime.fromisoformat(body["since"])
    until = datetime.datetime.fromisoformat(body["until"])
    assert until - since == datetime.timedelta(days=30)


def test_summary_interval_buckets_by_week(authed_client):
    _seed(
        [
            dict(status="published", created_at=datetime.datetime(2026, 9, 6, 23)),
            dict(status="published", created_at=datetime.datetime(2026, 9, 7, 1)),
            dict(status="failed", created_at=datetime.datetime(2026, 9, 9, 12)),
            dict(status="published", created_at=datetime.datetime(2026, 9, 13, 9)),
        ]
    )

    response = authed_client.get(
        "/v1/stats/publications/summary",
        params={
            "interval": "week",
            "since": "2026-09-01T00:00:00Z",
            "until": "2026-09-20T00:00:00Z",
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["interval"] == "week"
    assert body["total"] == 4
    assert body["groups"] == [
        {"period": "2026-08-31T00:00:00Z", "status": "published", "count": 1},
        {"period": "2026-09-07T00:00:00Z", "status": "published", "count": 2},
        {"period": "2026-09-07T00:00:00Z", "status": "failed", "count": 1},
    ]


def test_summary_interval_combines_with_group_by(authed_client):
    _seed(
        [
            dict(
                status="published",
                country_code="CM",
                created_at=datetime.datetime(2026, 7, 3),
            ),
            dict(
                status="published",
                country_code="CM",
                created_at=datetime.datetime(2026, 8, 3),
            ),
            dict(
                status="published",
                country_code="NG",
                created_at=datetime.datetime(2026, 8, 4),
            ),
        ]
    )

    response = authed_client.get(
        "/v1/stats/publications/summary",
        params={
            "interval": "month",
            "group_by": ["country_code"],
            "since": "2026-07-01T00:00:00Z",
            "until": "2026-09-01T00:00:00Z",
        },
    )

    groups = response.json()["groups"]
    assert [(g["period"], g["country_code"], g["count"]) for g in groups] == [
        ("2026-07-01T00:00:00Z", "CM", 1),
        ("2026-08-01T00:00:00Z", "CM", 1),
        ("2026-08-01T00:00:00Z", "NG", 1),
    ]


def test_query_enums_match_the_model():
    assert set(StatsGroupBy) == set(GROUPABLE_COLUMNS)
    assert set(StatsInterval) == set(DATE_BUCKET_UNITS)


TOKEN_URLS = [
    "/v1/stats/tokens",
    "/v1/stats/tokens/summary",
    "/v1/stats/tokens/linked",
]


def _token_event(event, days=0, platform="gmail", protocol="oauth2"):
    return dict(
        platform_name=platform,
        protocol=protocol,
        event=event,
        created_at=BASE_TIME + datetime.timedelta(days=days),
    )


@pytest.mark.parametrize("url", TOKEN_URLS)
def test_token_stats_need_their_scope(client, url):
    response = client.get(url, headers=_scoped_headers("gc:read"))

    assert response.status_code == 403
    assert response.json()["error"] == "Missing scope: stats:tokens:read."


@pytest.mark.parametrize("url", TOKEN_URLS)
def test_token_stats_scope_alone_is_enough(client, url):
    headers = _scoped_headers("stats:tokens:read")

    assert client.get(url, headers=headers).status_code == 200


def test_token_list_filters_and_pages_newest_first(authed_client):
    _seed(
        [
            _token_event("linked", 0),
            _token_event("linked", 1, platform="telegram", protocol="pnba"),
            _token_event("revoked", 2),
            _token_event("expired", 3),
        ],
        token_stats.TokenStats,
    )

    first = authed_client.get(
        "/v1/stats/tokens", params={"platform_name": "gmail", "limit": 2}
    ).json()
    second = authed_client.get(first["next"]).json()

    events = [row["event"] for page in (first, second) for row in page["data"]]
    assert events == ["expired", "revoked", "linked"]
    assert second["next"] is None


def test_summary_counts_events_per_month(authed_client):
    _seed(
        [
            _token_event("linked", 0),
            _token_event("linked", 1),
            _token_event("revoked", 2),
            _token_event("linked", 40),
        ],
        token_stats.TokenStats,
    )

    response = authed_client.get(
        "/v1/stats/tokens/summary",
        params={
            "interval": "month",
            "since": "2026-09-01T00:00:00Z",
            "until": "2026-11-01T00:00:00Z",
        },
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 4
    assert [(g["period"], g["event"], g["count"]) for g in body["groups"]] == [
        ("2026-09-01T00:00:00Z", "linked", 2),
        ("2026-09-01T00:00:00Z", "revoked", 1),
        ("2026-10-01T00:00:00Z", "linked", 1),
    ]


@pytest.mark.parametrize("url", TOKEN_URLS[:2])
def test_token_stats_reject_a_reversed_range(authed_client, url):
    response = authed_client.get(
        url,
        params={"since": "2026-09-02T00:00:00Z", "until": "2026-09-01T00:00:00Z"},
    )

    assert response.status_code == 400


def _mark_used(token_pk, days_ago):
    with get_session() as db:
        token_hash = db.query(TokenHash).filter_by(token_id=token_pk).one()
        token_hash.last_used_at = utc_now() - datetime.timedelta(days=days_ago)


def test_linked_counts_tokens_and_the_ones_in_use(authed_client):
    _mark_used(link_account("gmail", OAUTH2), days_ago=1)
    _mark_used(link_account("gmail", OAUTH2), days_ago=45)
    link_account("gmail", OAUTH2)
    link_account("telegram", PNBA)

    body = authed_client.get("/v1/stats/tokens/linked").json()
    since_60 = authed_client.get(
        "/v1/stats/tokens/linked",
        params={"active_since": (utc_now() - datetime.timedelta(days=60)).isoformat()},
    ).json()

    assert (body["linked"], body["active"]) == (4, 1)
    assert body["groups"] == [
        {"platform_name": "gmail", "protocol": "oauth2", "linked": 3, "active": 1},
        {"platform_name": "telegram", "protocol": "pnba", "linked": 1, "active": 0},
    ]
    assert since_60["active"] == 2


def test_token_group_by_matches_the_model():
    assert set(TokenStatsGroupBy) == set(token_stats.GROUPABLE_COLUMNS)
