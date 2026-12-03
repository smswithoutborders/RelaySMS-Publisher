# SPDX-License-Identifier: GPL-3.0-only
"""RevokeOAuth2Token handler."""

import logging

from grpc_interceptor.exceptions import InvalidArgument, Unauthenticated

from protos.v3 import publisher_pb2
from publisher import keys, tokens
from publisher.db import get_session
from publisher.models.server_identity_key import mark_key_used
from publisher.models.token_stats import TokenEvent

logger = logging.getLogger(__name__)


def revoke_oauth2_token(
    request, payload: bytes
) -> publisher_pb2.RevokeOAuth2TokenResponse:
    if not payload:
        raise InvalidArgument("token ciphertext is required in the request payload")

    with get_session() as s:
        try:
            token = keys.redeem_token(s, request.token_id, request.key_id, payload)
        except keys.KeyManagementError as exc:
            logger.warning("Token revocation refused: %s", exc)
            raise Unauthenticated("revocation failed") from None

        revocation = tokens.delete(s, token, TokenEvent.REVOKED)
        mark_key_used(s, request.key_id)
    logger.info("Token deleted: platform=%r", token.platform)
    tokens.revoke_upstream(revocation)

    return publisher_pb2.RevokeOAuth2TokenResponse(
        success=True, message="Successfully revoked and deleted token"
    )
