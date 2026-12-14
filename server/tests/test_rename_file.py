"""
Rename tests: POST /files/rename-file and the extension helper.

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
from enums import DeviceStatus, FileStatus
from files import file_helper
from server import app

REGISTER = "/auth/register"
CHALLENGE = "/auth/challenge"
VERIFY = "/auth/verify-challenge"
RENAME = "/files/rename-file"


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


def insert_file(
    sender_id: str,
    receiver_id: str,
    file_name: str = "dog.png",
    status: str = FileStatus.UPLOADED,
) -> str:
    file_id = str(uuid.uuid7())
    with DatabaseConnection() as conn:
        conn.execute(
            "INSERT INTO file (id, sender_id, receiver_id, file_name, object_key, size, "
            "content_type, checksum, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                file_id,
                sender_id,
                receiver_id,
                file_name,
                f"{receiver_id}/{file_id}",
                21800,
                "image/png",
                "0" * 64,
                status,
            ),
        )
    return file_id


def stored_name(file_id: str) -> str:
    with DatabaseConnection() as conn:
        row = conn.execute(
            "SELECT file_name FROM file WHERE id=?", (file_id,)
        ).fetchone()
    return row["file_name"]


class ExtensionTests(unittest.TestCase):
    def test_extension_of(self):
        cases = {
            "dog.png": ".png",
            "dog.PNG": ".png",
            "backup.tar.gz": ".tar.gz",
            "BACKUP.TAR.GZ": ".tar.gz",
            "notes.gz": ".gz",
            "my.photo.jpg": ".jpg",
            "README": "",
            ".tar.gz": ".gz",  # nothing before the multi-part extension
        }
        for name, expected in cases.items():
            with self.subTest(name=name):
                self.assertEqual(file_helper.extension_of(name), expected)


class RenameFileTests(unittest.TestCase):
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
        self.phone_id, self.phone_token = self.login_new_device("phone", "android")
        self.pc_id, self.pc_token = self.login_new_device("PC", "desktop")

    def login_new_device(self, name: str, platform: str) -> tuple[str, str]:
        """Register a device and run challenge/verify. Returns (device_id, token)."""
        key = Ed25519PrivateKey.generate()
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
        return device_id, response.json()["data"]["token"]

    def rename(self, token: str, file_id: str, file_name: str):
        return self.client.post(
            RENAME,
            json={"file_id": file_id, "file_name": file_name},
            headers=auth(token),
        )

    # --- Tests --------------------------------------------------------------------
    def test_sender_renames_and_extension_is_kept(self):
        file_id = insert_file(self.phone_id, self.pc_id, "dog.png")
        response = self.rename(self.phone_token, file_id, "holiday")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                "message": "File renamed.",
                "data": {"file_id": file_id, "file_name": "holiday.png"},
            },
        )
        self.assertEqual(stored_name(file_id), "holiday.png")

    def test_receiver_can_rename(self):
        file_id = insert_file(self.phone_id, self.pc_id)
        response = self.rename(self.pc_token, file_id, "from phone")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(stored_name(file_id), "from phone.png")

    def test_extension_normalized_and_multi_part_kept(self):
        cases = {
            ("dog.PNG", "holiday"): "holiday.png",
            ("backup.tar.gz", "old"): "old.tar.gz",
            ("README", "notes"): "notes",
            ("dog.png", "  照片_2026-1  "): "照片_2026-1.png",
        }
        for (old, new), expected in cases.items():
            with self.subTest(old=old, new=new):
                file_id = insert_file(self.phone_id, self.pc_id, old)
                response = self.rename(self.phone_token, file_id, new)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(response.json()["data"]["file_name"], expected)

    def test_invalid_names_are_400(self):
        file_id = insert_file(self.phone_id, self.pc_id)
        for bad in [
            "holiday.png",
            "my/holiday",
            "my\\holiday",
            "holiday!",
            "",
            "   ",
            "a" * 256,
        ]:
            with self.subTest(name=bad):
                response = self.rename(self.phone_token, file_id, bad)
                self.assertEqual(response.status_code, 400, response.text)
        self.assertEqual(stored_name(file_id), "dog.png")

    def test_unknown_file_is_404(self):
        response = self.rename(self.phone_token, str(uuid.uuid7()), "holiday")
        self.assertEqual(response.status_code, 404, response.text)

    def test_other_device_is_403(self):
        _, other_token = self.login_new_device("other", "android")
        file_id = insert_file(self.phone_id, self.pc_id)
        response = self.rename(other_token, file_id, "mine now")
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(stored_name(file_id), "dog.png")

    def test_pending_can_be_renamed(self):
        file_id = insert_file(self.phone_id, self.pc_id, status=FileStatus.PENDING)
        response = self.rename(self.phone_token, file_id, "holiday")
        self.assertEqual(response.status_code, 200, response.text)

    def test_downloaded_or_deleted_is_409(self):
        for status in (FileStatus.DOWNLOADED, FileStatus.DELETED):
            with self.subTest(status=status):
                file_id = insert_file(self.phone_id, self.pc_id, status=status)
                response = self.rename(self.phone_token, file_id, "holiday")
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(stored_name(file_id), "dog.png")

    def test_no_token_is_401(self):
        file_id = insert_file(self.phone_id, self.pc_id)
        response = self.client.post(
            RENAME, json={"file_id": file_id, "file_name": "holiday"}
        )
        self.assertEqual(response.status_code, 401, response.text)

    def test_revoked_caller_is_403(self):
        file_id = insert_file(self.phone_id, self.pc_id)
        with DatabaseConnection() as conn:
            conn.execute(
                "UPDATE device_info SET status=? WHERE id=?",
                (DeviceStatus.REVOKED, self.phone_id),
            )
        response = self.rename(self.phone_token, file_id, "holiday")
        self.assertEqual(response.status_code, 403, response.text)


if __name__ == "__main__":
    unittest.main()
