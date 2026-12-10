# SPDX-License-Identifier: GPL-3.0-only

import base64
import datetime
import hashlib
import logging
import time
from concurrent import futures
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import grpc
import pytest
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from sqlalchemy import event, func, select

import publisher.models  # noqa: F401  (registers every table on Base.metadata)
from lib_relaysms_payload_specs.generated import relaysms_spec_payload as rrs
from protos.v3 import publisher_pb2, publisher_pb2_grpc
from publisher import db, keys
from publisher.api.grpc import interceptors as grpc_interceptors
from publisher.api.grpc import server as grpc_server
from publisher.api.grpc.interceptors import LoggingInterceptor, V1AuthInterceptor
from publisher.api.grpc.server import V3_SERVICE, grpc_config, interceptors
from publisher.api.grpc.v3 import revoke_oauth2_token
from publisher.api.grpc.v3.servicer import PublisherServicerV3
from publisher.db import Base, get_session
from publisher.models.server_ephemeral_key import ServerEphemeralKey
from publisher.models.server_identity_key import get_public_key
from publisher.models.token import Token
from publisher.platforms import ipc
from relaysms_adapter_sdk import (
    AuthenticationError,
    InvalidParamsError,
    RateLimitedError,
    UpstreamError,
)
from tests.helpers import add_adapter, corrupt_database, token_events
from tools import client_helpers

OAUTH2_EXCHANGE = {
    "identifier": "user@example.org",
    "token": {"access_token": "access-token"},
    "name": None,
}
PNBA_EXCHANGE = {
    "identifier": "+237600000000",
    "token": {"session_string": "session-data"},
    "name": None,
}


def _public_key(key_id):
    with get_session() as s:
        return base64.urlsafe_b64decode(get_public_key(s, key_id)["public_key"])


@pytest.fixture(autouse=True)
def server_keys(monkeypatch):
    db.dispose_engine()
    Base.metadata.create_all(db.get_engine())
    with get_session() as s:
        keys.initialize_server_identity_keys(s)
    add_adapter("gmail", proto_id=0, cat_id=1)
    add_adapter("telegram", proto_id=1, cat_id=2)
    # Read server public keys from the db instead of over REST.
    monkeypatch.setattr(
        client_helpers,
        "fetch_server_identity_public_key",
        lambda _url, key_id: _public_key(key_id),
    )
    yield
    db.dispose_engine()


@pytest.fixture
def adapter(adapter_calls):
    return adapter_calls


@contextmanager
def serve():
    service = PublisherServicerV3()
    server = grpc.server(
        futures.ThreadPoolExecutor(max_workers=4), interceptors=interceptors()
    )
    publisher_pb2_grpc.add_PublisherServicer_to_server(service, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    try:
        with grpc.insecure_channel(f"127.0.0.1:{port}") as channel:
            yield publisher_pb2_grpc.PublisherStub(channel)
    finally:
        server.stop(None)


@pytest.fixture
def stub():
    with serve() as stub:
        yield stub


@pytest.fixture
def clock(monkeypatch):
    """The interceptor's clock, set by assigning clock.now."""
    clock = SimpleNamespace(now=time.time())
    monkeypatch.setattr(
        grpc_interceptors, "time", SimpleNamespace(time=lambda: clock.now)
    )
    return clock


@pytest.fixture
def clocked_stub(clock, stub):
    return stub


def replace_header(metadata, name, value):
    return [(key, value if key == name else old) for key, old in metadata]


def signed_metadata(method, payload=None, timestamp=None):
    _, _, metadata = client_helpers.build_v1_request_metadata(
        rest_api="", method_name=f"/publisher.v3.Publisher/{method}", payload=payload
    )
    if timestamp is not None:
        metadata = replace_header(metadata, "x-timestamp", str(timestamp))
    return metadata


def call(stub, method, request, payload=None):
    return getattr(stub, method)(request, metadata=signed_metadata(method, payload))


def rpc_error(stub, method, request, payload=None, metadata=None):
    with pytest.raises(grpc.RpcError) as error:
        if metadata is None:
            metadata = signed_metadata(method, payload)
        getattr(stub, method)(request, metadata=metadata)
    return error.value


def access_log(caplog, code):
    [record] = [r for r in caplog.records if f" - {code} - " in r.getMessage()]
    return record


def client_keys():
    keypairs = [X25519PrivateKey.generate() for _ in range(256)]
    public_keys = [
        publisher_pb2.PublicKey(key_id=i, public_key=kp.public_key().public_bytes_raw())
        for i, kp in enumerate(keypairs)
    ]
    return keypairs, public_keys


def server_public_key(response, key_id):
    return next(
        k.public_key
        for k in response.server_ephemeral_public_keys
        if k.key_id == key_id
    )


def decrypt_token(response, keypairs):
    key_id = response.key_id
    return rrs.v1_token_decrypt_client(
        ec_kid=keypairs[key_id].private_bytes_raw(),
        ss_kid_pk=client_helpers.fetch_server_identity_public_key("", key_id),
        es_kid_pk=server_public_key(response, key_id),
        key_id=key_id,
        received_payload=response.token_ciphertext,
    )


def encrypt_token(response, keypairs, token, key_id=1):
    """Encrypt a token as revoke does, with a slot (0-15) the server still holds."""
    ciphertext = rrs.v1_token_encrypt_client(
        ec_kid=keypairs[key_id].private_bytes_raw(),
        ss_kid_pk=client_helpers.fetch_server_identity_public_key("", key_id),
        es_kid_pk=server_public_key(response, key_id),
        key_id=key_id,
        token=token,
    )
    return ciphertext


def stored_token(token_id):
    """The stored token's data and hash, or None once it is deleted."""
    with get_session() as s:
        token = s.scalar(select(Token).where(Token.token_id == token_id))
        if token is None:
            return None
        return SimpleNamespace(
            data=token.token_data,
            hash=token.token_hash.token_hash,
            hash_id=token.token_hash.id,
        )


def set_token_id(token_id, new_token_id):
    with get_session() as s:
        token = s.scalar(select(Token).where(Token.token_id == token_id))
        token.token_id = new_token_id


def server_key_exists(token_id, key_id):
    with get_session() as s:
        return (
            s.scalar(
                select(ServerEphemeralKey.id).where(
                    ServerEphemeralKey.token_hash_id == stored_token(token_id).hash_id,
                    ServerEphemeralKey.key_index == key_id,
                )
            )
            is not None
        )


def exchange_oauth2(stub, adapter):
    adapter.results["exchange_code"] = OAUTH2_EXCHANGE
    keypairs, public_keys = client_keys()
    response = call(
        stub,
        "ExchangeOAuth2CodeAndStore",
        publisher_pb2.ExchangeOAuth2CodeAndStoreRequest(
            platform="gmail",
            authorization_code="auth-code",
            client_ephemeral_public_keys=public_keys,
        ),
    )
    return response, keypairs


def exchange_pnba(stub, adapter):
    adapter.results["verify_code"] = PNBA_EXCHANGE
    keypairs, public_keys = client_keys()
    response = call(
        stub,
        "ExchangePNBACodeAndStore",
        publisher_pb2.ExchangePNBACodeAndStoreRequest(
            platform="telegram",
            phone_number="+237600000000",
            authorization_code="12345",
            client_ephemeral_public_keys=public_keys,
        ),
    )
    return response, keypairs


AUTH_URL_REQUEST = publisher_pb2.GetOAuth2AuthorizationUrlRequest(platform="gmail")


def test_missing_auth_headers_are_rejected(stub):
    error = rpc_error(stub, "GetOAuth2AuthorizationUrl", AUTH_URL_REQUEST, metadata=[])

    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "missing required headers" in error.details()


@pytest.mark.parametrize(
    ("header", "value"),
    [("x-public-key-bin", b"short"), ("x-nonce-bin", b"\x00" * 24)],
)
def test_a_wrong_sized_key_or_nonce_is_rejected(stub, header, value):
    metadata = replace_header(
        signed_metadata("GetOAuth2AuthorizationUrl"), header, value
    )

    error = rpc_error(
        stub, "GetOAuth2AuthorizationUrl", AUTH_URL_REQUEST, metadata=metadata
    )

    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "wrong length" in error.details()


def test_an_unknown_key_id_is_rejected(stub):
    metadata = replace_header(
        signed_metadata("GetOAuth2AuthorizationUrl"), "x-key-id", "256"
    )
    error = rpc_error(
        stub, "GetOAuth2AuthorizationUrl", AUTH_URL_REQUEST, metadata=metadata
    )
    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "Invalid key_id 256" in error.details()


def test_replayed_request_is_rejected(stub, adapter):
    adapter.results["create_authorization_url"] = {"url": "https://auth.example.org"}
    metadata = signed_metadata("GetOAuth2AuthorizationUrl")
    stub.GetOAuth2AuthorizationUrl(AUTH_URL_REQUEST, metadata=metadata)

    error = rpc_error(
        stub, "GetOAuth2AuthorizationUrl", AUTH_URL_REQUEST, metadata=metadata
    )

    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "nonce has already been used" in error.details()


def test_a_nonce_is_kept_while_a_request_ahead_of_the_clock_is_acceptable(
    clock, clocked_stub, adapter
):
    adapter.results["create_authorization_url"] = {"url": "https://auth.example.org"}
    ttl = grpc_config.nonce_ttl_seconds
    # A client whose clock is ahead by half the window.
    metadata = signed_metadata(
        "GetOAuth2AuthorizationUrl", timestamp=int(clock.now) + ttl // 2
    )
    clocked_stub.GetOAuth2AuthorizationUrl(AUTH_URL_REQUEST, metadata=metadata)
    clock.now += ttl

    error = rpc_error(
        clocked_stub, "GetOAuth2AuthorizationUrl", AUTH_URL_REQUEST, metadata=metadata
    )

    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "nonce has already been used" in error.details()


def test_a_request_from_before_the_server_started_is_rejected(clock, clocked_stub):
    metadata = signed_metadata(
        "GetOAuth2AuthorizationUrl", timestamp=int(clock.now) - 1
    )

    error = rpc_error(
        clocked_stub, "GetOAuth2AuthorizationUrl", AUTH_URL_REQUEST, metadata=metadata
    )

    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "predates the server's start" in error.details()


def test_a_request_that_fails_to_decrypt_leaves_its_nonce_unused(stub, adapter):
    adapter.results["create_authorization_url"] = {"url": "https://auth.example.org"}
    metadata = signed_metadata("GetOAuth2AuthorizationUrl")
    [ciphertext] = [value for key, value in metadata if key == "x-payload-bin"]
    tampered = bytes([ciphertext[0] ^ 1]) + ciphertext[1:]
    error = rpc_error(
        stub,
        "GetOAuth2AuthorizationUrl",
        AUTH_URL_REQUEST,
        metadata=replace_header(metadata, "x-payload-bin", tampered),
    )
    assert "decryption failed" in error.details()

    stub.GetOAuth2AuthorizationUrl(AUTH_URL_REQUEST, metadata=metadata)


def test_a_full_nonce_cache_refuses_requests_instead_of_forgetting_nonces(
    set_config, adapter
):
    adapter.results["create_authorization_url"] = {"url": "https://auth.example.org"}
    set_config(grpc_server, "grpc_config", nonce_cache_size=1)
    with serve() as stub:
        metadata = signed_metadata("GetOAuth2AuthorizationUrl")
        stub.GetOAuth2AuthorizationUrl(AUTH_URL_REQUEST, metadata=metadata)

        full = rpc_error(stub, "GetOAuth2AuthorizationUrl", AUTH_URL_REQUEST)
        replay = rpc_error(
            stub, "GetOAuth2AuthorizationUrl", AUTH_URL_REQUEST, metadata=metadata
        )

    assert full.code() == grpc.StatusCode.UNAVAILABLE
    assert replay.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "nonce has already been used" in replay.details()


def test_request_signed_for_another_method_is_rejected(stub):
    metadata = signed_metadata("GetPNBACode")

    error = rpc_error(
        stub, "GetOAuth2AuthorizationUrl", AUTH_URL_REQUEST, metadata=metadata
    )

    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "method name" in error.details()


def test_missing_required_field_is_rejected(stub, caplog):
    request = publisher_pb2.GetOAuth2AuthorizationUrlRequest()

    error = rpc_error(stub, "GetOAuth2AuthorizationUrl", request)

    assert error.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert "Missing required field: platform" in error.details()
    record = access_log(caplog, "INVALID_ARGUMENT")
    assert record.levelno == logging.WARNING
    assert record.getMessage().endswith("Missing required field: platform")


def test_unsupported_platform_is_unimplemented(stub):
    request = publisher_pb2.GetOAuth2AuthorizationUrlRequest(platform="unknown")

    error = rpc_error(stub, "GetOAuth2AuthorizationUrl", request)

    assert error.code() == grpc.StatusCode.UNIMPLEMENTED


def test_adapter_error_is_reported_as_internal(stub, adapter, caplog):
    adapter.results["create_authorization_url"] = UpstreamError("adapter crashed")

    error = rpc_error(stub, "GetOAuth2AuthorizationUrl", AUTH_URL_REQUEST)

    assert error.code() == grpc.StatusCode.INTERNAL
    assert error.details().startswith("Oops! Something went wrong")
    assert access_log(caplog, "INTERNAL").levelno == logging.ERROR


def test_unexpected_error_hides_details(stub, monkeypatch):
    def call(*_args):
        raise RuntimeError("internal detail")

    monkeypatch.setattr(ipc, "call", call)

    error = rpc_error(stub, "GetOAuth2AuthorizationUrl", AUTH_URL_REQUEST)

    assert error.code() == grpc.StatusCode.INTERNAL
    assert "internal detail" not in error.details()


@pytest.mark.parametrize(
    ("method_name", "level"),
    [
        ("/grpc.health.v1.Health/Check", logging.DEBUG),
        ("/publisher.v3.Publisher/GetPNBACode", logging.INFO),
    ],
)
def test_passing_calls_log_at_info_and_health_checks_at_debug(
    caplog, method_name, level
):
    caplog.set_level(logging.DEBUG)
    context = MagicMock()
    context.code.return_value = None

    LoggingInterceptor().intercept(
        lambda request, context: None, None, context, method_name
    )

    [record] = [r for r in caplog.records if " - OK -" in r.getMessage()]
    assert record.levelno == level


def test_other_services_skip_request_auth():
    interceptor = V1AuthInterceptor(
        services=[V3_SERVICE], nonce_ttl_seconds=60, nonce_cache_size=1
    )

    result = interceptor.intercept(
        lambda request, context: "served",
        None,
        MagicMock(),
        "/grpc.health.v1.Health/Check",
    )

    assert result == "served"


def test_authorization_url_comes_from_the_adapter_with_a_generated_verifier(
    stub, adapter
):
    adapter.results["create_authorization_url"] = {
        "url": "https://auth.example.org/authorize",
        "state": "state-1",
        "code_verifier": "verifier-1",
        "client_id": "client-1",
        "scope": "email",
        "redirect_url": "https://app.example.org/callback",
    }
    request = publisher_pb2.GetOAuth2AuthorizationUrlRequest(
        platform="gmail",
        state="state-1",
        redirect_url="https://app.example.org/callback",
        autogenerate_code_verifier=True,
    )

    response = call(stub, "GetOAuth2AuthorizationUrl", request)

    assert response.authorization_url == "https://auth.example.org/authorize"
    assert response.state == "state-1"
    assert response.code_verifier == "verifier-1"
    _, method, sent = adapter.calls[-1]
    assert method == "create_authorization_url"
    assert sent.state == "state-1"
    assert sent.redirect_url == "https://app.example.org/callback"
    # Asked to generate one, the Publisher makes the PKCE verifier itself.
    assert len(sent.code_verifier) >= 43


def test_exchange_oauth2_code_stores_token(stub, adapter):
    response, keypairs = exchange_oauth2(stub, adapter)

    assert response.success
    assert response.account_identifier == "user@example.org"
    assert response.platform == "gmail"
    assert len(response.server_ephemeral_public_keys) == 256
    token = stored_token(response.token_id)
    assert token.data["account_id"] == "user@example.org"
    raw_token = decrypt_token(response, keypairs)
    assert hashlib.sha256(raw_token).digest() == token.hash
    assert token_events() == [("gmail", "oauth2", "linked")]


def test_exchange_oauth2_code_needs_256_client_keys(stub, adapter):
    _, public_keys = client_keys()
    request = publisher_pb2.ExchangeOAuth2CodeAndStoreRequest(
        platform="gmail",
        authorization_code="auth-code",
        client_ephemeral_public_keys=public_keys[:10],
    )

    error = rpc_error(stub, "ExchangeOAuth2CodeAndStore", request)

    assert error.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert "exactly 256 keys" in error.details()


def test_exchange_oauth2_code_accepts_client_keys_in_any_order(stub, adapter):
    adapter.results["exchange_code"] = OAUTH2_EXCHANGE
    keypairs, public_keys = client_keys()
    request = publisher_pb2.ExchangeOAuth2CodeAndStoreRequest(
        platform="gmail",
        authorization_code="auth-code",
        client_ephemeral_public_keys=reversed(public_keys),
    )

    response = call(stub, "ExchangeOAuth2CodeAndStore", request)

    raw_token = decrypt_token(response, keypairs)
    assert hashlib.sha256(raw_token).digest() == stored_token(response.token_id).hash


@pytest.mark.parametrize(
    "key_ids",
    [list(range(256, 512)), [0] * 256],
    ids=["out_of_range", "duplicate"],
)
def test_exchange_oauth2_code_needs_client_key_ids_0_to_255(stub, adapter, key_ids):
    _, public_keys = client_keys()
    for key, key_id in zip(public_keys, key_ids, strict=True):
        key.key_id = key_id
    request = publisher_pb2.ExchangeOAuth2CodeAndStoreRequest(
        platform="gmail",
        authorization_code="auth-code",
        client_ephemeral_public_keys=public_keys,
    )

    error = rpc_error(stub, "ExchangeOAuth2CodeAndStore", request)

    assert error.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert "each key_id 0-255 exactly once" in error.details()


def test_revoke_oauth2_token_deletes_it_and_revokes_upstream(stub, adapter):
    exchanged, keypairs = exchange_oauth2(stub, adapter)
    payload = encrypt_token(exchanged, keypairs, decrypt_token(exchanged, keypairs))
    request = publisher_pb2.RevokeOAuth2TokenRequest(
        token_id=exchanged.token_id, key_id=1
    )

    response = call(stub, "RevokeOAuth2Token", request, payload=payload)

    assert response.success
    assert stored_token(exchanged.token_id) is None
    _, method, sent = adapter.calls[-1]
    assert method == "revoke"
    assert sent.account.identifier == "user@example.org"
    assert [event for *_, event in token_events()] == ["linked", "revoked"]


def test_revoke_oauth2_token_accepts_zero_ids(stub, adapter):
    exchanged, keypairs = exchange_oauth2(stub, adapter)
    set_token_id(exchanged.token_id, 0)
    payload = encrypt_token(
        exchanged, keypairs, decrypt_token(exchanged, keypairs), key_id=0
    )
    request = publisher_pb2.RevokeOAuth2TokenRequest(token_id=0, key_id=0)

    response = call(stub, "RevokeOAuth2Token", request, payload=payload)

    assert response.success
    assert stored_token(0) is None


def test_revoke_oauth2_token_with_wrong_token_is_rejected(stub, adapter):
    exchanged, keypairs = exchange_oauth2(stub, adapter)
    payload = encrypt_token(exchanged, keypairs, b"not the real token")
    request = publisher_pb2.RevokeOAuth2TokenRequest(
        token_id=exchanged.token_id, key_id=1
    )

    error = rpc_error(stub, "RevokeOAuth2Token", request, payload=payload)

    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "revocation failed" in error.details()
    assert stored_token(exchanged.token_id) is not None
    assert server_key_exists(exchanged.token_id, 1)


def test_revoke_oauth2_token_with_out_of_range_key_id_is_rejected(
    stub, adapter, caplog
):
    exchanged, keypairs = exchange_oauth2(stub, adapter)
    payload = encrypt_token(exchanged, keypairs, decrypt_token(exchanged, keypairs))
    request = publisher_pb2.RevokeOAuth2TokenRequest(
        token_id=exchanged.token_id, key_id=256
    )

    error = rpc_error(stub, "RevokeOAuth2Token", request, payload=payload)

    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "Key ID out of range" in caplog.text


def test_a_token_without_a_hash_is_logged_as_an_error(stub, adapter, caplog):
    exchanged, keypairs = exchange_oauth2(stub, adapter)
    payload = encrypt_token(exchanged, keypairs, decrypt_token(exchanged, keypairs))
    with get_session() as s:
        token = s.scalar(select(Token).where(Token.token_id == exchanged.token_id))
        s.delete(token.token_hash)
    request = publisher_pb2.RevokeOAuth2TokenRequest(
        token_id=exchanged.token_id, key_id=1
    )

    error = rpc_error(stub, "RevokeOAuth2Token", request, payload=payload)

    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    [record] = [r for r in caplog.records if r.name == "publisher.keys"]
    assert record.levelno == logging.ERROR


def _failed_redeem_work(monkeypatch, token_id, key_id, payload):
    """Return a failed redeem_token's SQL statements and its token decrypt count."""
    statements, decrypts = [], []
    decrypt = rrs.v1_token_decrypt_server

    def counted_decrypt(**kwargs):
        decrypts.append(kwargs["key_id"])
        return decrypt(**kwargs)

    def record(_conn, _cursor, statement, *_args):
        statements.append(statement)

    monkeypatch.setattr(rrs, "v1_token_decrypt_server", counted_decrypt)
    event.listen(db.get_engine(), "before_cursor_execute", record)
    try:
        with pytest.raises(keys.KeyManagementError), get_session() as s:
            keys.redeem_token(s, token_id, key_id, payload)
    finally:
        event.remove(db.get_engine(), "before_cursor_execute", record)
    return statements, len(decrypts)


def test_failed_token_checks_do_the_same_work(stub, adapter, monkeypatch):
    exchanged, keypairs = exchange_oauth2(stub, adapter)
    payload = encrypt_token(exchanged, keypairs, b"not the real token")
    unknown_token = (exchanged.token_id + 1) % 2**32
    used_slot, live_slot = exchanged.key_id, 1

    work = [
        _failed_redeem_work(monkeypatch, unknown_token, live_slot, payload),
        _failed_redeem_work(monkeypatch, exchanged.token_id, used_slot, payload),
        _failed_redeem_work(monkeypatch, exchanged.token_id, live_slot, payload),
    ]

    assert work[0] == work[1] == work[2]
    statements, decrypts = work[0]
    assert decrypts == 1
    assert not any(st.lstrip().upper().startswith("DELETE") for st in statements)


def test_revoke_keeps_slot_when_a_later_step_fails(stub, adapter, monkeypatch):
    exchanged, keypairs = exchange_oauth2(stub, adapter)
    payload = encrypt_token(exchanged, keypairs, decrypt_token(exchanged, keypairs))
    request = publisher_pb2.RevokeOAuth2TokenRequest(
        token_id=exchanged.token_id, key_id=1
    )

    def crash(*_args):
        raise RuntimeError("database down")

    monkeypatch.setattr(revoke_oauth2_token, "mark_key_used", crash)

    error = rpc_error(stub, "RevokeOAuth2Token", request, payload=payload)

    assert error.code() == grpc.StatusCode.INTERNAL
    assert stored_token(exchanged.token_id) is not None
    assert server_key_exists(exchanged.token_id, 1)
    assert all(method != "revoke" for _, method, _ in adapter.calls)


def test_revoke_deletes_the_token_even_if_the_platform_fails(stub, adapter):
    exchanged, keypairs = exchange_oauth2(stub, adapter)
    adapter.results["revoke"] = UpstreamError("platform down")
    payload = encrypt_token(exchanged, keypairs, decrypt_token(exchanged, keypairs))
    request = publisher_pb2.RevokeOAuth2TokenRequest(
        token_id=exchanged.token_id, key_id=1
    )

    response = call(stub, "RevokeOAuth2Token", request, payload=payload)

    assert response.success
    assert stored_token(exchanged.token_id) is None


def test_get_pnba_code_returns_the_adapter_message_and_expiry(stub, adapter):
    adapter.results["send_code"] = {
        "message": "Code sent",
        "expires_at": "2026-10-01T12:00:00+00:00",
    }
    request = publisher_pb2.GetPNBACodeRequest(
        platform="telegram", phone_number="+237600000000"
    )

    response = call(stub, "GetPNBACode", request)

    assert response.success
    assert response.message == "Code sent"
    expected = datetime.datetime(2026, 10, 1, 12, tzinfo=datetime.UTC)
    assert response.expires_at == int(expected.timestamp())


def test_get_pnba_code_reports_adapter_rejection(stub, adapter):
    adapter.results["send_code"] = InvalidParamsError("Invalid phone number")
    request = publisher_pb2.GetPNBACodeRequest(
        platform="telegram", phone_number="+237600000000"
    )

    error = rpc_error(stub, "GetPNBACode", request)

    assert error.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert error.details() == "Invalid phone number"


def test_exchange_pnba_code_asks_for_password_with_two_step_verification(stub, adapter):
    adapter.results["verify_code"] = {"password_required": True}
    _, public_keys = client_keys()
    request = publisher_pb2.ExchangePNBACodeAndStoreRequest(
        platform="telegram",
        phone_number="+237600000000",
        authorization_code="12345",
        client_ephemeral_public_keys=public_keys,
    )

    response = call(stub, "ExchangePNBACodeAndStore", request)

    assert response.success
    assert response.two_step_verification_enabled
    assert not response.token_ciphertext
    with get_session() as s:
        assert s.scalar(select(func.count(Token.id))) == 0


def test_a_rejected_code_reaches_the_client(stub, adapter):
    adapter.results["verify_code"] = AuthenticationError("Wrong code.")
    _, public_keys = client_keys()
    request = publisher_pb2.ExchangePNBACodeAndStoreRequest(
        platform="telegram",
        phone_number="+237600000000",
        authorization_code="0",
        client_ephemeral_public_keys=public_keys,
    )

    error = rpc_error(stub, "ExchangePNBACodeAndStore", request)

    assert error.code() == grpc.StatusCode.INVALID_ARGUMENT
    assert error.details() == "Wrong code."


def test_a_rate_limited_adapter_is_resource_exhausted(stub, adapter):
    adapter.results["send_code"] = RateLimitedError("Slow down.", retry_after=30)
    request = publisher_pb2.GetPNBACodeRequest(
        platform="telegram", phone_number="+237600000000"
    )

    error = rpc_error(stub, "GetPNBACode", request)

    assert error.code() == grpc.StatusCode.RESOURCE_EXHAUSTED


def test_exchange_pnba_code_checks_the_password(stub, adapter):
    adapter.results["verify_password"] = PNBA_EXCHANGE
    _, public_keys = client_keys()
    request = publisher_pb2.ExchangePNBACodeAndStoreRequest(
        platform="telegram",
        phone_number="+237600000000",
        authorization_code="12345",
        password="pw",
        client_ephemeral_public_keys=public_keys,
    )

    response = call(stub, "ExchangePNBACodeAndStore", request)

    assert response.token_ciphertext
    _, method, sent = adapter.calls[-1]
    assert (method, sent.password) == ("verify_password", "pw")


def test_exchange_pnba_code_stores_session(stub, adapter):
    response, keypairs = exchange_pnba(stub, adapter)

    assert response.success
    assert response.account_identifier == "+237600000000"
    token = stored_token(response.token_id)
    assert token.data["token"] == {"session_string": "session-data"}
    raw_token = decrypt_token(response, keypairs)
    assert hashlib.sha256(raw_token).digest() == token.hash
    assert token_events() == [("telegram", "pnba", "linked")]


def test_revoke_pnba_token_deletes_it_and_revokes_upstream(stub, adapter):
    exchanged, keypairs = exchange_pnba(stub, adapter)
    payload = encrypt_token(exchanged, keypairs, decrypt_token(exchanged, keypairs))
    request = publisher_pb2.RevokePNBATokenRequest(
        token_id=exchanged.token_id, key_id=1
    )

    response = call(stub, "RevokePNBAToken", request, payload=payload)

    assert response.success
    assert stored_token(exchanged.token_id) is None
    _, method, sent = adapter.calls[-1]
    assert method == "revoke"
    assert sent.account.token == {"session_string": "session-data"}
    assert [event for *_, event in token_events()] == ["linked", "revoked"]


def test_revoke_pnba_token_with_wrong_token_is_rejected(stub, adapter, caplog):
    exchanged, keypairs = exchange_pnba(stub, adapter)
    payload = encrypt_token(exchanged, keypairs, b"not the real token")
    request = publisher_pb2.RevokePNBATokenRequest(
        token_id=exchanged.token_id, key_id=1
    )

    error = rpc_error(stub, "RevokePNBAToken", request, payload=payload)

    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "Token revocation refused: Token" in caplog.text
    assert stored_token(exchanged.token_id) is not None


def test_sync_keys_replaces_the_key_pool(stub, adapter):
    exchanged, keypairs = exchange_oauth2(stub, adapter)
    payload = encrypt_token(exchanged, keypairs, decrypt_token(exchanged, keypairs))
    _, new_public_keys = client_keys()
    request = publisher_pb2.SyncKeysRequest(
        token_id=exchanged.token_id,
        key_id=1,
        client_ephemeral_public_keys=new_public_keys,
    )

    response = call(stub, "SyncKeys", request, payload=payload)

    assert response.success
    old_keys = {k.public_key for k in exchanged.server_ephemeral_public_keys}
    new_keys = {k.public_key for k in response.server_ephemeral_public_keys}
    assert len(new_keys) == 256
    assert not old_keys & new_keys
    token_hash_id = stored_token(exchanged.token_id).hash_id
    with get_session() as s:
        pool_size = s.scalar(
            select(func.count(ServerEphemeralKey.id)).where(
                ServerEphemeralKey.token_hash_id == token_hash_id
            )
        )
    assert pool_size == 256


def test_sync_keys_accepts_zero_ids(stub, adapter):
    exchanged, keypairs = exchange_oauth2(stub, adapter)
    set_token_id(exchanged.token_id, 0)
    payload = encrypt_token(
        exchanged, keypairs, decrypt_token(exchanged, keypairs), key_id=0
    )
    _, new_public_keys = client_keys()
    request = publisher_pb2.SyncKeysRequest(
        token_id=0, key_id=0, client_ephemeral_public_keys=new_public_keys
    )

    response = call(stub, "SyncKeys", request, payload=payload)

    assert response.success


def test_sync_keys_with_wrong_token_is_rejected(stub, adapter, caplog):
    exchanged, keypairs = exchange_oauth2(stub, adapter)
    payload = encrypt_token(exchanged, keypairs, b"not the real token")
    _, new_public_keys = client_keys()
    request = publisher_pb2.SyncKeysRequest(
        token_id=exchanged.token_id,
        key_id=1,
        client_ephemeral_public_keys=new_public_keys,
    )

    error = rpc_error(stub, "SyncKeys", request, payload=payload)

    assert error.code() == grpc.StatusCode.UNAUTHENTICATED
    assert "sync failed" in error.details()
    assert "Key sync refused: Token" in caplog.text


def test_database_fault_during_auth_returns_internal_error(stub, tmp_path):
    # Signing reads the server key, so it runs before the database breaks.
    metadata = signed_metadata("GetOAuth2AuthorizationUrl")

    with corrupt_database(tmp_path):
        error = rpc_error(
            stub,
            "GetOAuth2AuthorizationUrl",
            publisher_pb2.GetOAuth2AuthorizationUrlRequest(),
            metadata=metadata,
        )

    assert error.code() == grpc.StatusCode.INTERNAL
    assert error.details() == grpc_interceptors.INTERNAL_ERROR
