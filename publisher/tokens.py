# SPDX-License-Identifier: GPL-3.0-only
"""Revoking stored platform tokens upstream and deleting idle ones."""

import datetime
import logging

from sqlalchemy.orm import Session

from publisher.models import platform_adapter as platform_adapters
from publisher.models import token_stats
from publisher.models.platform_adapter import PlatformAdapter
from publisher.models.token import Token, get_idle
from publisher.models.token_stats import TokenEvent
from publisher.platforms import ipc
from relaysms_adapter_sdk import Account, AdapterError, RevokeRequest

logger = logging.getLogger(__name__)


def account(token: Token) -> Account:
    """The linked account a stored token belongs to, as adapters take it."""
    return Account(
        identifier=token.token_data["account_id"], token=token.token_data["token"]
    )


type Revocation = tuple[PlatformAdapter, RevokeRequest]


def _revocation(session: Session, token: Token) -> Revocation | None:
    """The adapter and request that revoke a token, or None if no adapter serves it."""
    try:
        adapter = platform_adapters.get_for_protocol(
            session, token.platform, token.proto_id, include_disabled=True
        )
    except NotImplementedError:
        logger.warning(
            "No adapter for %r: token %d can't be revoked upstream.",
            token.platform,
            token.token_id,
        )
        return None
    return adapter, RevokeRequest(account(token))


def revoke_upstream(revocation: Revocation | None) -> None:
    """Revoke a token at the platform after its deletion commits, logging failures."""
    if revocation is None:
        return
    adapter, request = revocation
    try:
        ipc.call(adapter, "revoke", request)
    except AdapterError as e:
        logger.error("Upstream revoke failed at %r: %s", adapter.name, e.message)
    except Exception:
        logger.exception("Unexpected error revoking a token at %r.", adapter.name)


def delete(session: Session, token: Token, event: TokenEvent) -> Revocation | None:
    """Delete a token and record why.

    Pass the returned revocation to revoke_upstream after the deletion commits.
    """
    found = _revocation(session, token)
    session.delete(token)
    token_stats.record(session, event, token)
    return found


def delete_idle(
    session: Session, older_than: datetime.datetime
) -> list[tuple[str, Revocation | None]]:
    """Delete tokens unused since older_than, returning platforms and revocations."""
    deleted = []
    for token in get_idle(session, older_than):
        deleted.append((token.platform, delete(session, token, TokenEvent.EXPIRED)))
    session.flush()
    return deleted
