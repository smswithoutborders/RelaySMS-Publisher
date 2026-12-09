# SPDX-License-Identifier: GPL-3.0-only

import base64

import pytest
from fastapi.testclient import TestClient

from publisher import keys
from publisher.api.rest.v1 import server_keys
from publisher.db import get_session
from publisher.models.server_identity_key import get_private_key


@pytest.fixture(autouse=True)
def identity_keys(test_db):
    with get_session() as s:
        keys.initialize_server_identity_keys(s)


def test_lists_every_public_key_in_order(client):
    listed = client.get("/v1/server-keys").json()

    assert [k["key_id"] for k in listed] == list(range(256))


def test_get_returns_the_public_half_of_the_identity_key(client):
    body = client.get("/v1/server-keys/7").json()

    with get_session() as s:
        public = get_private_key(s, 7).public_key().public_bytes_raw()
    assert body == {
        "key_id": 7,
        "public_key": base64.urlsafe_b64encode(public).decode(),
    }


@pytest.mark.parametrize("key_id", ["256", "-1", "abc"])
def test_get_rejects_ids_outside_0_255(client, key_id):
    assert client.get(f"/v1/server-keys/{key_id}").status_code == 422


def test_a_database_fault_is_a_500_that_hides_its_message(app, monkeypatch):
    def wrong_key(db):
        raise ValueError("Wrong key, or the database file is corrupted.")

    monkeypatch.setattr(server_keys, "get_public_keys", wrong_key)

    response = TestClient(app, raise_server_exceptions=False).get("/v1/server-keys")

    assert response.status_code == 500
    assert "Wrong key" not in response.text


def test_get_database_fault_is_a_500_that_hides_its_message(app, tmp_path, monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from publisher import db

    corrupt_db = tmp_path / "corrupt.db"
    corrupt_db.write_bytes(b"not a valid sqlcipher database")
    engine = create_engine(
        "sqlite://",
        creator=db._make_sqlcipher3_creator(str(corrupt_db), b"\x00" * 32),
    )
    monkeypatch.setattr(db, "_session_factory", sessionmaker(bind=engine))

    response = TestClient(app, raise_server_exceptions=False).get("/v1/server-keys/7")

    assert response.status_code == 500
    assert "Wrong key" not in response.text


def test_get_missing_key_still_returns_404(app, test_db):
    from publisher.models.server_identity_key import ServerIdentityKey

    with get_session() as s:
        s.query(ServerIdentityKey).filter_by(key_index=7).delete()
        s.commit()

    response = TestClient(app, raise_server_exceptions=False).get("/v1/server-keys/7")

    assert response.status_code == 404
