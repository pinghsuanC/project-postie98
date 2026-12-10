"""
Unregister tests: POST /auth/unregister.

Run from inside server/:
    python -m unittest discover -s tests -v
"""

import base64
import os
import unittest
import uuid

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

# CI has no .env; config.py requires HMAC_SECRET at import, so set a default
# BEFORE importing the app. The DB is patched to TEST_DB_PATH in setUpClass.
os.environ.setdefault("HMAC_SECRET", "test-secret-not-for-production")

from fastapi.testclient import TestClient

import db.database_connection as db_conn
from config import TEST_DB_PATH
from db.database_connection import DatabaseConnection
from enums import (
    DevicePairStatus,
    DeviceStatus,
    FileStatus,
    PairingRequestStatus,
    SessionStatus,
)
from server import app

REGISTER = "/auth/register"
CHALLENGE = "/auth/challenge"
VERIFY = "/auth/verify-challenge"
ME = "/auth/me"
UNREGISTER = "/auth/unregister"


# --- Helpers ------------------------------------------------------------------
def public_pem(key: Ed25519PrivateKey) -> str:
    return (
        key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )


def sign(key: Ed25519PrivateKey, challenge: str) -> str:
    return base64.b64encode(key.sign(challenge.encode())).decode()


def auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def fetch_one(sql: str, params: tuple) -> dict | None:
    with DatabaseConnection() as conn:
        row = conn.execute(sql, params).fetchone()
    return dict(row) if row else None


def insert_pair(a: str, b: str) -> str:
    pair_id = str(uuid.uuid7())
    device_1_id, device_2_id = sorted((a, b))
    with DatabaseConnection() as conn:
        conn.execute(
            "INSERT INTO device_pair (id, device_1_id, device_2_id, status) "
            "VALUES (?, ?, ?, ?)",
            (pair_id, device_1_id, device_2_id, DevicePairStatus.ACTIVE),
        )
    return pair_id


def insert_file(sender_id: str, receiver_id: str, status: str) -> str:
    file_id = str(uuid.uuid7())
    with DatabaseConnection() as conn:
        conn.execute(
            "INSERT INTO file (id, sender_id, receiver_id, file_name, object_key, "
            "size, content_type, checksum, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                file_id,
                sender_id,
                receiver_id,
                "dog.png",
                f"{receiver_id}/{file_id}",
                10,
                "image/png",
                "0" * 64,
                status,
            ),
        )
    return file_id


def insert_pairing_request(device_id: str) -> str:
    request_id = str(uuid.uuid7())
    with DatabaseConnection() as conn:
        conn.execute(
            "INSERT INTO pairing_request (id, device_1_id, status, token_hashed) "
            "VALUES (?, ?, ?, ?)",
            (request_id, device_id, PairingRequestStatus.PENDING, uuid.uuid4().hex),
        )
    return request_id


class UnregisterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db_path = db_conn.DB_PATH
        TEST_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
        TEST_DB_PATH.unlink(missing_ok=True)  # start from an empty DB
        db_conn.DB_PATH = TEST_DB_PATH

        cls._client_cm = TestClient(app)
        cls.client = cls._client_cm.__enter__()

    @classmethod
    def tearDownClass(cls):
        cls._client_cm.__exit__(None, None, None)
        db_conn.DB_PATH = cls._orig_db_path
        TEST_DB_PATH.unlink(missing_ok=True)

    def setUp(self):
        self.phone_id, self.phone_token, self.phone_key = self.login_new_device(
            "phone", "android"
        )
        self.pc_id, self.pc_token, _ = self.login_new_device("PC", "desktop")

    def login_new_device(
        self, name: str, platform: str, key: Ed25519PrivateKey | None = None
    ) -> tuple[str, str, Ed25519PrivateKey]:
        """Register a device and run challenge/verify. Returns (device_id, token, key)."""
        key = key or Ed25519PrivateKey.generate()
        fingerprint = uuid.uuid4().hex
        response = self.client.post(
            REGISTER,
            json={
                "name": name,
                "platform": platform,
                "public_key": public_pem(key),
                "fingerprint": fingerprint,
            },
        )
        self.assertIn(response.status_code, (200, 201), response.text)
        device_id = response.json()["data"]["device_id"]

        response = self.client.post(CHALLENGE, json={"device_id": device_id})
        self.assertEqual(response.status_code, 200, response.text)
        challenge = response.json()["data"]["challenge"]

        response = self.client.post(
            VERIFY,
            json={
                "device_id": device_id,
                "challenge": challenge,
                "signature": sign(key, challenge),
                "fingerprint": fingerprint,
            },
        )
        self.assertEqual(response.status_code, 200, response.text)
        return device_id, response.json()["data"]["token"], key

    def unregister(self, token: str):
        return self.client.post(UNREGISTER, headers=auth(token))

    def device_row(self, device_id: str) -> dict:
        return fetch_one("SELECT * FROM device_info WHERE id=?", (device_id,))

    # --- Success ------------------------------------------------------------------
    def test_unregister_returns_device_id(self):
        response = self.unregister(self.phone_token)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {"message": "Device unregistered.", "data": {"device_id": self.phone_id}},
        )

    def test_device_is_revoked_and_identifiers_cleared(self):
        self.unregister(self.phone_token)
        row = self.device_row(self.phone_id)
        self.assertEqual(row["status"], DeviceStatus.REVOKED)
        self.assertIsNone(row["fingerprint"])
        self.assertIsNone(row["public_key"])
        self.assertEqual(row["name"], "phone")  # row kept for history

    def test_sessions_are_revoked(self):
        self.unregister(self.phone_token)
        row = fetch_one(
            "SELECT COUNT(*) AS n FROM session WHERE device_id=? AND status=?",
            (self.phone_id, SessionStatus.ACTIVE),
        )
        self.assertEqual(row["n"], 0)
        response = self.client.get(ME, headers=auth(self.phone_token))
        self.assertEqual(response.status_code, 401, response.text)

    def test_pair_is_revoked(self):
        pair_id = insert_pair(self.phone_id, self.pc_id)
        self.unregister(self.phone_token)
        row = fetch_one("SELECT status FROM device_pair WHERE id=?", (pair_id,))
        self.assertEqual(row["status"], DevicePairStatus.REVOKED)

    def test_pending_pairing_request_is_rejected(self):
        request_id = insert_pairing_request(self.phone_id)
        self.unregister(self.phone_token)
        row = fetch_one("SELECT status FROM pairing_request WHERE id=?", (request_id,))
        self.assertEqual(row["status"], PairingRequestStatus.REJECTED)

    def test_other_device_is_untouched(self):
        insert_pair(self.phone_id, self.pc_id)
        self.unregister(self.phone_token)
        self.assertEqual(self.device_row(self.pc_id)["status"], DeviceStatus.ACTIVE)
        response = self.client.get(ME, headers=auth(self.pc_token))
        self.assertEqual(response.status_code, 200, response.text)

    def test_downloaded_and_deleted_files_do_not_block(self):
        insert_file(self.phone_id, self.pc_id, FileStatus.DOWNLOADED)
        insert_file(self.pc_id, self.phone_id, FileStatus.DELETED)
        response = self.unregister(self.phone_token)
        self.assertEqual(response.status_code, 200, response.text)

    def test_same_key_can_register_again(self):
        self.unregister(self.phone_token)
        new_id, _, _ = self.login_new_device("phone", "android", key=self.phone_key)
        self.assertNotEqual(new_id, self.phone_id)

    # --- Refused ------------------------------------------------------------------
    def assert_refused(self, response):
        self.assertEqual(response.status_code, 409, response.text)
        row = self.device_row(self.phone_id)
        self.assertEqual(row["status"], DeviceStatus.ACTIVE)
        self.assertIsNotNone(row["fingerprint"])
        self.assertIsNotNone(row["public_key"])

    def test_pending_sent_file_blocks(self):
        insert_file(self.phone_id, self.pc_id, FileStatus.PENDING)
        self.assert_refused(self.unregister(self.phone_token))

    def test_uploaded_received_file_blocks(self):
        insert_file(self.pc_id, self.phone_id, FileStatus.UPLOADED)
        self.assert_refused(self.unregister(self.phone_token))

    def test_refusal_changes_nothing(self):
        pair_id = insert_pair(self.phone_id, self.pc_id)
        insert_file(self.phone_id, self.pc_id, FileStatus.UPLOADED)
        self.assert_refused(self.unregister(self.phone_token))
        row = fetch_one("SELECT status FROM device_pair WHERE id=?", (pair_id,))
        self.assertEqual(row["status"], DevicePairStatus.ACTIVE)
        response = self.client.get(ME, headers=auth(self.phone_token))
        self.assertEqual(response.status_code, 200, response.text)

    # --- Auth ---------------------------------------------------------------------
    def test_second_unregister_with_old_token_is_401(self):
        self.unregister(self.phone_token)
        response = self.unregister(self.phone_token)
        self.assertEqual(response.status_code, 401, response.text)

    def test_without_auth_header_is_rejected(self):
        response = self.client.post(UNREGISTER)
        self.assertIn(response.status_code, (401, 403), response.text)

    def test_with_invalid_token_is_401(self):
        response = self.unregister("garbage")
        self.assertEqual(response.status_code, 401, response.text)


if __name__ == "__main__":
    unittest.main()
