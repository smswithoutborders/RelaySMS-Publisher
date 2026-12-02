# SPDX-License-Identifier: GPL-3.0-only
"""Migrations and the queries that differ between databases, on each dialect."""

import datetime
import hashlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from sqlalchemy import LargeBinary, func, select, text
from sqlalchemy.dialects import mysql
from sqlalchemy.exc import IntegrityError

from lib_relaysms_payload_specs.generated import relaysms_spec_payload as rrs
from publisher import credentials, db, keys, publications
from publisher.credentials import CredentialConflictError, CredentialExistsError
from publisher.db import Base, pagination
from publisher.models import audit_event, publication_stats, token_stats
from publisher.models import platform_adapter_job as jobs
from publisher.models import token as tokens
from publisher.models import token_hash as token_hashes
from publisher.models.audit_event import AuditAction
from publisher.models.credential import ALL_SCOPES, Scope
from publisher.models.payload_segment import PayloadSegment
from publisher.models.payload_session import PayloadSession
from publisher.models.platform_adapter import PlatformAdapter
from publisher.models.publication_stats import PublicationStats, StatsFilters
from publisher.models.server_identity_key import get_private_key, get_public_keys
from publisher.models.token import Token
from publisher.models.token_hash import TokenHash
from tests.helpers import can_log_in, create_credential, link_account

# tests/summary.py groups this module's results by database.
SUMMARY_BY = "dialect"
UTC = datetime.UTC
UNICODE = "Ünïcødé ✉️ 🚀 文字"


def at(*args: int) -> datetime.datetime:
    return datetime.datetime(*args, tzinfo=UTC)  # pyright: ignore[reportArgumentType]


def adapter(adapter_id: str, name: str, proto_id: int) -> PlatformAdapter:
    return PlatformAdapter(
        id=adapter_id,
        source_url=f"https://github.com/smswithoutborders/{name}",
        commit="0" * 40,
        name=name,
        display_name=UNICODE,
        proto_id=proto_id,
        cat_id=0,
    )


def add_stats(*created: datetime.datetime) -> list[int]:
    with db.get_session() as session:
        rows = [
            PublicationStats(status="published", platform_name="gmail", created_at=c)
            for c in created
        ]
        session.add_all(rows)
        session.flush()
        return [row.id for row in rows]


def test_migrations_downgrade_and_upgrade_again(alembic_config):
    command.downgrade(alembic_config, "base")
    command.upgrade(alembic_config, "head")


def _same_type(context, inspected_column, metadata_column, inspected, metadata):
    # MySQL creates LargeBinary(32) as TINYBLOB, the smallest blob that fits.
    if (
        isinstance(inspected, mysql.TINYBLOB)
        and isinstance(metadata, LargeBinary)
        and (metadata.length or 256) <= 255
    ):
        return False
    return None


def test_models_match_migrations():
    with db.get_engine().connect() as conn:
        context = MigrationContext.configure(conn, opts={"compare_type": _same_type})
        assert compare_metadata(context, Base.metadata) == []


def test_credential_create_update_and_login(fast_hasher):
    password = create_credential("Ops.Admin", ["creds:read"])

    with db.get_session() as session:
        credential = credentials.get_or_raise(session, "ops.admin")
        credentials.update(session, credential, scopes=["creds:read", "creds:write"])

    assert can_log_in("OPS.ADMIN", password)
    assert not can_log_in("ops.admin", "wrong")
    with db.get_session() as session:
        assert credentials.get_or_raise(session, "ops.admin").scopes == {
            "creds:read",
            "creds:write",
        }
    with pytest.raises(CredentialExistsError), db.get_session() as session:
        credentials.create(session, "ops.admin", ["creds:read"])


def test_concurrent_credential_change_is_refused(fast_hasher):
    create_credential("ops", ["creds:read"])

    first, second = db.get_session_factory()(), db.get_session_factory()()
    try:
        stale = credentials.get_or_raise(first, "ops")
        fresh = credentials.get_or_raise(second, "ops")
        credentials.update(second, fresh, active=False)
        second.commit()

        with pytest.raises(CredentialConflictError):
            credentials.update(first, stale, active=False)
    finally:
        first.close()
        second.close()


def test_timestamps_come_back_as_utc():
    plus_one = datetime.timezone(datetime.timedelta(hours=1))
    (row_id,) = add_stats(datetime.datetime(2026, 3, 1, 0, 30, tzinfo=plus_one))

    with db.get_session() as session:
        created_at = session.get_one(PublicationStats, row_id).created_at

    assert created_at == at(2026, 2, 28, 23, 30)
    assert created_at.tzinfo == UTC


def test_pages_cover_every_row_once_in_both_directions():
    tie = at(2026, 3, 2, 12)
    created = [at(2026, 3, 1), tie, tie, tie, at(2026, 3, 3), at(2026, 3, 4)]
    ids = add_stats(*created)
    times = dict(zip(ids, created, strict=True))
    newest_first = sorted(ids, key=lambda i: (times[i], i), reverse=True)

    pages, cursor = [], None
    with db.get_session() as session:
        while True:
            page = publication_stats.list_stats(
                session, filters=StatsFilters(), limit=2, cursor=cursor
            )
            pages.append([item["id"] for item in page.items])
            if page.next_cursor is None:
                break
            cursor = pagination.decode_cursor(page.next_cursor)

        assert [i for p in pages for i in p] == newest_first

        back = publication_stats.list_stats(
            session,
            filters=StatsFilters(),
            limit=2,
            cursor=pagination.decode_cursor(page.prev_cursor),  # pyright: ignore[reportArgumentType]
        )
        assert [item["id"] for item in back.items] == pages[-2]


@pytest.mark.parametrize(
    ("interval", "expected"),
    [
        ("day", {
            at(2026, 3, 2): 1, at(2026, 3, 4): 1, at(2026, 3, 8): 1,
            at(2026, 3, 9): 1, at(2026, 4, 15): 1,
        }),
        ("week", {at(2026, 3, 2): 3, at(2026, 3, 9): 1, at(2026, 4, 13): 1}),
        ("month", {at(2026, 3, 1): 4, at(2026, 4, 1): 1}),
        ("year", {at(2026, 1, 1): 5}),
    ],
)  # fmt: skip
def test_summary_buckets_by_period(interval, expected):
    # 2026-03-02 and 2026-03-09 are Mondays.
    add_stats(
        at(2026, 3, 2, 0, 0),
        at(2026, 3, 4, 13, 0),
        at(2026, 3, 8, 23, 59, 59),
        at(2026, 3, 9, 0, 0),
        at(2026, 4, 15, 8, 0),
    )
    filters = StatsFilters(since=at(2026, 1, 1), until=at(2027, 1, 1))

    with db.get_session() as session:
        groups = publication_stats.summarize(
            session, group_by=["status"], filters=filters, interval=interval
        )

    assert {group["period"]: group["count"] for group in groups} == expected


def test_adapter_name_and_protocol_are_unique():
    with db.get_session() as session:
        session.add(adapter("gmail-0", "gmail", 0))

    with pytest.raises(IntegrityError), db.get_session() as session:
        session.add(adapter("gmail-copy", "gmail", 0))

    with db.get_session() as session:
        session.add(adapter("gmail-1", "gmail", 1))
        assert session.get_one(PlatformAdapter, "gmail-0").display_name == UNICODE


def create_job(session) -> jobs.PlatformAdapterJob:
    return jobs.create(session, adapter_id="gmail-0", action="install", source_url="x")


def test_one_job_per_adapter_until_it_finishes():
    with db.get_session() as session:
        job = create_job(session)

    with pytest.raises(jobs.JobBusyError), db.get_session() as session:
        create_job(session)

    full_log = ["pip output " + UNICODE] * 10_000
    with db.get_session() as session:
        jobs.finish(session, job.id, state="failed", log=full_log)
    with db.get_session() as session:
        assert session.get_one(jobs.PlatformAdapterJob, job.id).log.endswith(UNICODE)
        create_job(session)


def test_tokens_are_stored_encrypted_and_found_by_hash():
    data = {"account_id": UNICODE, "token": {"access_token": "a" * 5000}}
    with db.get_session() as session:
        token = tokens.create(session, "gmail", 0, 0, data)
        _, raw = token_hashes.create(session, token.id)
        token_pk, token_id = token.id, token.token_id

    with db.get_session() as session:
        stored = session.execute(
            text("SELECT token_data FROM tokens WHERE id = :id"), {"id": token_pk}
        ).scalar_one()
        assert "account_id" not in stored
        assert session.get_one(Token, token_pk).token_data == data
        assert 0 <= token_id < 2**32

        found = session.scalars(
            select(TokenHash).where(
                TokenHash.token_hash == hashlib.sha256(raw).digest()
            )
        ).one()
        assert found.token_id == token_pk


def test_token_stats_migration_backfills_links_and_grants_administrators(
    alembic_config, fast_hasher
):
    command.downgrade(alembic_config, "021")
    token_pk = link_account("gmail", 0)
    with db.get_session() as session:
        linked_at = session.get_one(Token, token_pk).created_at
    create_credential("admin", ALL_SCOPES - {Scope.STATS_TOKENS_READ})
    create_credential("analyst", ["creds:read"])

    command.upgrade(alembic_config, "head")

    with db.get_session() as session:
        [row] = session.scalars(select(token_stats.TokenStats)).all()
        assert (row.platform_name, row.protocol, row.event) == (
            "gmail",
            "oauth2",
            "linked",
        )
        assert row.created_at.replace(tzinfo=None) == linked_at.replace(tzinfo=None)
        assert credentials.get_or_raise(session, "admin").is_administrator
        assert Scope.STATS_TOKENS_READ not in (
            credentials.get_or_raise(session, "analyst").scopes
        )


def test_linked_tokens_count_the_ones_used_since():
    with db.get_session() as session:
        for days_ago in (1, 40, None):
            token = tokens.create(session, "gmail", 0, 0, {"account_id": "a"})
            token_hash, _ = token_hashes.create(session, token.id)
            if days_ago is not None:
                token_hash.last_used_at = at(2026, 3, 31) - datetime.timedelta(
                    days=days_ago
                )
        session.flush()

        groups = tokens.count_linked(session, at(2026, 3, 1))

    assert groups == [
        {"platform_name": "gmail", "protocol": "oauth2", "linked": 3, "active": 1}
    ]


def test_server_identity_keys_round_trip():
    with db.get_session() as session:
        keys.initialize_server_identity_keys(session, count=3)

    with db.get_session() as session:
        public_keys = get_public_keys(session)
        private = get_private_key(session, 2)

    assert [key["key_id"] for key in public_keys] == [0, 1, 2]
    assert len(private.public_key().public_bytes_raw()) == 32


def test_audit_details_keep_json_and_unicode():
    details = {"note": UNICODE, "scopes": sorted(ALL_SCOPES), "count": 3}
    with db.get_session() as session:
        audit_event.record(session, AuditAction.AUTH_LOGIN, actor=None, details=details)

    with db.get_session() as session:
        page = audit_event.list_events(session, scopes=ALL_SCOPES, limit=10)

    assert [event.details for event in page.items] == [details]


def _segments() -> list[str]:
    payload = rrs.V1Payloads(
        contents=b"x" * 1000, k_id=5, len_att=600, t_id=7, sess_id=9
    )
    return [segment.decode() for segment in payload.split(rrs.Transports.SMS)]


def _store_segment(session, sms: str):
    payload_raw, raw_segment, _ = publications.validate(sms)
    return publications._store_segment_and_try_join(
        session, sender_id="sender", payload_raw=payload_raw, raw_segment=raw_segment
    )


def _in_overlapping_transactions(work_first, work_second):
    """Run two functions in overlapping transactions, as two workers would."""
    first_done, second_started = threading.Event(), threading.Event()

    def run_first():
        with db.get_session() as session:
            result = work_first(session)
            first_done.set()
            assert second_started.wait(5), "the second worker never started"
            time.sleep(0.2)  # Lets the second reach the lock before this commits.
        return result

    def run_second():
        first_done.wait(5)
        second_started.set()
        with db.get_session() as session:
            return work_second(session)

    with ThreadPoolExecutor(2) as pool:
        return pool.submit(run_first), pool.submit(run_second)


def _store_both(first: str, second: str):
    futures = _in_overlapping_transactions(
        lambda session: _store_segment(session, first),
        lambda session: _store_segment(session, second),
    )
    return tuple(future.result() for future in futures)


def test_segments_arriving_together_share_one_session():
    first, second, *_ = _segments()

    assert _store_both(first, second) == (None, None)

    with db.get_session() as session:
        assert session.scalar(select(func.count(PayloadSession.id))) == 1
        assert session.scalar(select(func.count(PayloadSegment.id))) == 2


def test_the_last_segments_arriving_together_are_joined():
    *earlier, second_last, last = _segments()
    with db.get_session() as session:
        for segment in earlier:
            assert _store_segment(session, segment) is None

    first, second = _store_both(second_last, last)

    assert first is None
    assert second is not None
    with db.get_session() as session:
        assert session.scalar(select(func.count(PayloadSession.id))) == 0


SLOT = 20


def _token_with_key_pools() -> tuple[int, tuple[bytes, bytes]]:
    """Create a token with key pools, returning its token_id and SLOT's public keys."""
    client_keys = [X25519PrivateKey.generate() for _ in range(256)]
    client_public = [k.public_key().public_bytes_raw() for k in client_keys]
    with db.get_session() as session:
        keys.initialize_server_identity_keys(session)
        token = tokens.create(session, "gmail", 0, 0, {"account_id": "a", "token": {}})
        token_hash, _ = token_hashes.create(session, token.id)
        server_public = keys.sync_token_pools(
            session,
            token_hash,
            [
                SimpleNamespace(key_id=i, public_key=pk)
                for i, pk in enumerate(client_public)
            ],
        )
        return token.token_id, (server_public[SLOT], client_public[SLOT])


def _consume_slot(session, token_id):
    slot = keys.get_token_slot(session, token_id, SLOT)
    keys.consume_token_slot(session, slot)
    return slot.server_key.public_key, slot.client_key.public_key


def test_engines_leave_query_parameters_out_of_errors():
    assert db.get_engine().hide_parameters


def test_a_key_slot_can_be_used_once():
    token_id, public_keys = _token_with_key_pools()

    with db.get_session() as session:
        assert _consume_slot(session, token_id) == public_keys

    with (
        pytest.raises(keys.KeyUnavailableError, match="used or missing"),
        db.get_session() as session,
    ):
        _consume_slot(session, token_id)


def test_one_of_two_workers_using_a_key_slot_at_once_gets_it():
    token_id, public_keys = _token_with_key_pools()

    def use(session):
        return _consume_slot(session, token_id)

    first, second = _in_overlapping_transactions(use, use)

    assert first.result() == public_keys
    with pytest.raises(
        keys.KeyUnavailableError, match=f"key {SLOT} of token {token_id} was consumed"
    ):
        second.result()
