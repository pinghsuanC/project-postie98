"""
File transfer tests: prepare-upload -> finish-upload -> check/prepare-download -> finish-download.

Run from inside server/:
    python -m unittest discover -s tests -v

Needs:  pip install httpx   (FastAPI's TestClient uses it)

Object storage (R2) is mocked: no network calls are made.
"""

import base64
import os
import unittest
import uuid
from unittest.mock import patch

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

# CI has no .env; config.py requires HMAC_SECRET at import, so set a default
# BEFORE importing the app. The DB is patched to TEST_DB_PATH in setUpClass.
os.environ.setdefault("HMAC_SECRET", "test-secret-not-for-production")

from fastapi.testclient import TestClient

import db.database_connection as db_conn
from config import TEST_DB_PATH
from db.database_connection import DatabaseConnection
from enums import DevicePairStatus, DeviceStatus, FileStatus
from server import app

REGISTER = "/auth/register"
CHALLENGE = "/auth/challenge"
VERIFY = "/auth/verify-challenge"

PREPARE_UPLOAD = "/files/prepare-upload"
FINISH_UPLOAD = "/files/finish-upload"
CHECK_PENDING = "/files/check-pending-download"
PREPARE_DOWNLOAD = "/files/prepare-download"
FINISH_DOWNLOAD = "/files/finish-download"
PREPARE_BATCH_UPLOAD = "/files/prepare-batch-upload"
FINISH_BATCH_UPLOAD = "/files/finish-batch-upload"

FAKE_PUT_URL = "https://r2.example/put"
FAKE_GET_URL = "https://r2.example/get"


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


def db_file(file_id: str) -> dict | None:
    with DatabaseConnection() as conn:
        row = conn.execute("SELECT * FROM file WHERE id=?", (file_id,)).fetchone()
    return dict(row) if row else None


def insert_pair(a: str, b: str, status: str = DevicePairStatus.ACTIVE) -> None:
    """Insert a pair the way the server must: smaller id first."""
    device_1_id, device_2_id = sorted((a, b))
    with DatabaseConnection() as conn:
        conn.execute(
            "INSERT INTO device_pair (id, device_1_id, device_2_id, status) "
            "VALUES (?, ?, ?, ?)",
            (str(uuid.uuid7()), device_1_id, device_2_id, status),
        )


def set_pair_status(a: str, b: str, status: str) -> None:
    device_1_id, device_2_id = sorted((a, b))
    with DatabaseConnection() as conn:
        conn.execute(
            "UPDATE device_pair SET status=? WHERE device_1_id=? AND device_2_id=?",
            (status, device_1_id, device_2_id),
        )


def set_device_status(device_id: str, status: str) -> None:
    with DatabaseConnection() as conn:
        conn.execute("UPDATE device_info SET status=? WHERE id=?", (status, device_id))


class FileFlowTests(unittest.TestCase):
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
        # Replace object storage with a mock for every test
        patcher = patch("files.routes.ObjectStorage")
        self.storage_cls = patcher.start()
        self.addCleanup(patcher.stop)
        self.storage = self.storage_cls.return_value
        self.storage.get_put_presigned_url.return_value = FAKE_PUT_URL
        self.storage.get_get_presigned_url.return_value = FAKE_GET_URL
        self.storage.delete_objects.return_value = set()

        # Fresh sender and receiver per test, so tests don't affect each other
        self.sender_id, self.sender_token = self.login_new_device()
        self.receiver_id, self.receiver_token = self.login_new_device()
        insert_pair(self.sender_id, self.receiver_id)  # sending needs a pair

    # --- Auth helpers -------------------------------------------------------------
    def login_new_device(self) -> tuple[str, str]:
        """Register a device and run challenge/verify. Returns (device_id, token)."""
        key = Ed25519PrivateKey.generate()
        fingerprint = uuid.uuid4().hex
        response = self.client.post(
            REGISTER,
            json={
                "name": "test-device",
                "platform": "desktop",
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

    # --- File helpers -------------------------------------------------------------
    def prepare_upload(self, token=None, receiver_id=None, size=123, **overrides):
        body = {
            "file_name": "hello.txt",
            "size": size,
            "content_type": "text/plain",
            "checksum": "abc123",
            "receiver_id": receiver_id or self.receiver_id,
            **overrides,
        }
        return self.client.post(
            PREPARE_UPLOAD, json=body, headers=auth(token or self.sender_token)
        )

    def finish_upload(self, file_id: str, token=None):
        return self.client.post(
            FINISH_UPLOAD,
            json={"file_id": file_id},
            headers=auth(token or self.sender_token),
        )

    def finish_download(self, file_ids: list[str], token=None):
        return self.client.post(
            FINISH_DOWNLOAD,
            json={"file_ids": file_ids},
            headers=auth(token or self.receiver_token),
        )

    def uploaded_file(self, size=123) -> str:
        """Create a file that has been fully uploaded. Returns its id."""
        response = self.prepare_upload(size=size)
        self.assertEqual(response.status_code, 200, response.text)
        file_id = response.json()["data"]["file_id"]

        self.storage.head_object.return_value = {"ContentLength": size}
        response = self.finish_upload(file_id)
        self.assertEqual(response.status_code, 200, response.text)
        return file_id

    # =============================================================================
    # prepare-upload
    # =============================================================================
    def test_prepare_upload_returns_presigned_url_and_pending_file(self):
        response = self.prepare_upload()

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["upload_url"], FAKE_PUT_URL)

        row = db_file(data["file_id"])
        self.assertIsNotNone(row)
        self.assertEqual(row["status"], FileStatus.PENDING)
        self.assertEqual(row["sender_id"], self.sender_id)
        self.assertEqual(row["receiver_id"], self.receiver_id)
        self.assertEqual(row["object_key"], f"{self.receiver_id}/{data['file_id']}")
        self.storage.get_put_presigned_url.assert_called_once_with(
            key=row["object_key"]
        )

    def test_prepare_upload_without_auth_header_is_401(self):
        response = self.client.post(
            PREPARE_UPLOAD,
            json={
                "file_name": "hello.txt",
                "size": 1,
                "content_type": "text/plain",
                "checksum": "abc",
                "receiver_id": self.receiver_id,
            },
        )
        self.assertEqual(response.status_code, 401, response.text)

    def test_prepare_upload_with_invalid_token_is_401(self):
        response = self.prepare_upload(token="not-a-real-token")
        self.assertEqual(response.status_code, 401, response.text)
        self.storage.get_put_presigned_url.assert_not_called()

    def assert_not_paired_404(self, response) -> None:
        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(
            response.json()["detail"], "Receiver not found or not paired with you"
        )
        self.storage.get_put_presigned_url.assert_not_called()

    def test_prepare_upload_to_unknown_receiver_is_404(self):
        self.assert_not_paired_404(self.prepare_upload(receiver_id=str(uuid.uuid4())))

    def test_prepare_upload_to_revoked_receiver_is_404(self):
        set_device_status(self.receiver_id, DeviceStatus.REVOKED)
        self.assert_not_paired_404(self.prepare_upload())

    def test_prepare_upload_to_unpaired_device_is_404(self):
        other_id, _ = self.login_new_device()
        self.assert_not_paired_404(self.prepare_upload(receiver_id=other_id))

    def test_prepare_upload_after_pair_revoked_is_404(self):
        set_pair_status(self.sender_id, self.receiver_id, DevicePairStatus.REVOKED)
        self.assert_not_paired_404(self.prepare_upload())

    def test_prepare_upload_works_from_either_side_of_the_pair(self):
        # the pair row stores the smaller id first; sending back must work too
        response = self.prepare_upload(
            token=self.receiver_token, receiver_id=self.sender_id
        )
        self.assertEqual(response.status_code, 200, response.text)

    def test_prepare_upload_from_revoked_sender_is_403(self):
        set_device_status(self.sender_id, DeviceStatus.REVOKED)
        response = self.prepare_upload()
        self.assertEqual(response.status_code, 403, response.text)

    def test_prepare_upload_with_non_uuid_receiver_is_422(self):
        response = self.prepare_upload(receiver_id="not-a-uuid")
        self.assertEqual(response.status_code, 422, response.text)

    def test_prepare_upload_missing_fields_is_422(self):
        response = self.client.post(
            PREPARE_UPLOAD,
            json={"receiver_id": self.receiver_id},
            headers=auth(self.sender_token),
        )
        self.assertEqual(response.status_code, 422, response.text)

    # =============================================================================
    # finish-upload
    # =============================================================================
    def test_finish_upload_marks_file_uploaded(self):
        file_id = self.prepare_upload(size=42).json()["data"]["file_id"]
        self.storage.head_object.return_value = {"ContentLength": 42}

        response = self.finish_upload(file_id)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["file_id"], file_id)
        self.assertEqual(db_file(file_id)["status"], FileStatus.UPLOADED)
        self.storage.head_object.assert_called_once_with(
            f"{self.receiver_id}/{file_id}"
        )

    def test_finish_upload_unknown_file_is_404(self):
        response = self.finish_upload(str(uuid.uuid4()))
        self.assertEqual(response.status_code, 404, response.text)

    def test_finish_upload_by_non_sender_is_403(self):
        file_id = self.prepare_upload().json()["data"]["file_id"]
        self.storage.head_object.return_value = {"ContentLength": 123}

        response = self.finish_upload(file_id, token=self.receiver_token)

        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(db_file(file_id)["status"], FileStatus.PENDING)

    def test_finish_upload_twice_is_409(self):
        file_id = self.uploaded_file()

        response = self.finish_upload(file_id)

        self.assertEqual(response.status_code, 409, response.text)

    def test_finish_upload_when_object_missing_is_409(self):
        file_id = self.prepare_upload().json()["data"]["file_id"]
        self.storage.head_object.return_value = None

        response = self.finish_upload(file_id)

        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(db_file(file_id)["status"], FileStatus.PENDING)

    def test_finish_upload_with_size_mismatch_is_409(self):
        file_id = self.prepare_upload(size=100).json()["data"]["file_id"]
        self.storage.head_object.return_value = {"ContentLength": 99}

        response = self.finish_upload(file_id)

        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(db_file(file_id)["status"], FileStatus.PENDING)

    def test_finish_upload_with_invalid_token_is_401(self):
        file_id = self.prepare_upload().json()["data"]["file_id"]
        response = self.finish_upload(file_id, token="not-a-real-token")
        self.assertEqual(response.status_code, 401, response.text)

    def test_finish_upload_with_non_uuid_file_id_is_422(self):
        response = self.finish_upload("not-a-uuid")
        self.assertEqual(response.status_code, 422, response.text)

    # =============================================================================
    # check-pending-download
    # =============================================================================
    def test_check_pending_with_nothing_returns_empty_list(self):
        response = self.client.get(CHECK_PENDING, headers=auth(self.receiver_token))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["files"], [])

    def test_check_pending_lists_uploaded_files_for_receiver(self):
        file_id = self.uploaded_file()

        response = self.client.get(CHECK_PENDING, headers=auth(self.receiver_token))

        self.assertEqual(response.status_code, 200, response.text)
        ids = [f["id"] for f in response.json()["data"]["files"]]
        self.assertEqual(ids, [file_id])

    def test_check_pending_ignores_files_not_yet_uploaded(self):
        self.prepare_upload()  # still pending

        response = self.client.get(CHECK_PENDING, headers=auth(self.receiver_token))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["files"], [])

    def test_check_pending_does_not_show_files_to_sender(self):
        self.uploaded_file()

        response = self.client.get(CHECK_PENDING, headers=auth(self.sender_token))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["files"], [])

    def test_check_pending_with_invalid_token_is_401(self):
        response = self.client.get(CHECK_PENDING, headers=auth("not-a-real-token"))
        self.assertEqual(response.status_code, 401, response.text)

    # =============================================================================
    # prepare-download
    # =============================================================================
    def test_prepare_download_returns_file_objects_with_urls(self):
        file_id = self.uploaded_file(size=77)

        response = self.client.get(PREPARE_DOWNLOAD, headers=auth(self.receiver_token))

        self.assertEqual(response.status_code, 200, response.text)
        objects = response.json()["data"]["file_objects"]
        self.assertEqual(len(objects), 1)
        self.assertEqual(
            objects[0],
            {
                "file_id": file_id,
                "file_name": "hello.txt",
                "size": 77,
                "content_type": "text/plain",
                "checksum": "abc123",
                "download_url": FAKE_GET_URL,
            },
        )
        self.storage.get_get_presigned_url.assert_called_once_with(
            f"{self.receiver_id}/{file_id}"
        )

    def test_prepare_download_with_no_files_returns_empty_list(self):
        response = self.client.get(PREPARE_DOWNLOAD, headers=auth(self.receiver_token))

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["file_objects"], [])

    def test_prepare_download_with_invalid_token_is_401(self):
        response = self.client.get(PREPARE_DOWNLOAD, headers=auth("not-a-real-token"))
        self.assertEqual(response.status_code, 401, response.text)

    # =============================================================================
    # finish-download
    # =============================================================================
    def test_finish_download_deletes_objects_and_marks_deleted(self):
        file_id = self.uploaded_file()

        response = self.finish_download([file_id])

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertEqual(data["finished"], [file_id])
        self.assertEqual(data["failed_deletion_ids"], [])
        self.assertEqual(db_file(file_id)["status"], FileStatus.DELETED)
        self.storage.delete_objects.assert_called_once_with(
            [f"{self.receiver_id}/{file_id}"]
        )

    def test_finish_download_storage_failure_leaves_file_downloaded(self):
        ok_id = self.uploaded_file()
        bad_id = self.uploaded_file()
        self.storage.delete_objects.return_value = {f"{self.receiver_id}/{bad_id}"}

        response = self.finish_download([ok_id, bad_id])

        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()["data"]
        self.assertCountEqual(data["finished"], [ok_id, bad_id])
        self.assertEqual(data["failed_deletion_ids"], [bad_id])
        self.assertIn(bad_id, response.json()["message"])
        self.assertEqual(db_file(ok_id)["status"], FileStatus.DELETED)
        self.assertEqual(db_file(bad_id)["status"], FileStatus.DOWNLOADED)

    def test_finish_download_unknown_ids_is_404(self):
        response = self.finish_download([str(uuid.uuid4())])
        self.assertEqual(response.status_code, 404, response.text)
        self.storage.delete_objects.assert_not_called()

    def test_finish_download_by_non_receiver_is_404(self):
        file_id = self.uploaded_file()

        response = self.finish_download([file_id], token=self.sender_token)

        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(db_file(file_id)["status"], FileStatus.UPLOADED)

    def test_finish_download_of_pending_file_is_404(self):
        file_id = self.prepare_upload().json()["data"]["file_id"]

        response = self.finish_download([file_id])

        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(db_file(file_id)["status"], FileStatus.PENDING)

    def test_finish_download_twice_is_404(self):
        file_id = self.uploaded_file()
        self.assertEqual(self.finish_download([file_id]).status_code, 200)

        response = self.finish_download([file_id])

        self.assertEqual(response.status_code, 404, response.text)

    def test_finish_download_mixed_ids_only_finishes_known(self):
        file_id = self.uploaded_file()

        response = self.finish_download([file_id, str(uuid.uuid4())])

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["data"]["finished"], [file_id])

    def test_finish_download_empty_list_is_422(self):
        response = self.finish_download([])
        self.assertEqual(response.status_code, 422, response.text)

    def test_finish_download_with_invalid_token_is_401(self):
        file_id = self.uploaded_file()
        response = self.finish_download([file_id], token="not-a-real-token")
        self.assertEqual(response.status_code, 401, response.text)

    # =============================================================================
    # Full round trip
    # =============================================================================
    def test_full_transfer_round_trip(self):
        file_id = self.uploaded_file(size=10)

        pending = self.client.get(CHECK_PENDING, headers=auth(self.receiver_token))
        self.assertEqual([f["id"] for f in pending.json()["data"]["files"]], [file_id])

        download = self.client.get(PREPARE_DOWNLOAD, headers=auth(self.receiver_token))
        self.assertEqual(
            download.json()["data"]["file_objects"][0]["download_url"], FAKE_GET_URL
        )

        self.assertEqual(self.finish_download([file_id]).status_code, 200)

        pending = self.client.get(CHECK_PENDING, headers=auth(self.receiver_token))
        self.assertEqual(pending.json()["data"]["files"], [])

    # =============================================================================
    # Batch helpers
    # =============================================================================
    @staticmethod
    def file_info(ref: str, size: int = 10) -> dict:
        return {
            "file_name": f"{ref}.txt",
            "size": size,
            "content_type": "text/plain",
            "checksum": f"sum-{ref}",
            "client_ref": ref,
        }

    def prepare_batch(self, files: list[dict], token=None, receiver_id=None):
        return self.client.post(
            PREPARE_BATCH_UPLOAD,
            json={"receiver_id": receiver_id or self.receiver_id, "files": files},
            headers=auth(token or self.sender_token),
        )

    def finish_batch(self, file_ids: list[str], token=None):
        return self.client.post(
            FINISH_BATCH_UPLOAD,
            json={"file_ids": file_ids},
            headers=auth(token or self.sender_token),
        )

    def prepared_batch(self, sizes: list[int]) -> list[str]:
        """Prepare one pending file per size. Returns file ids in order."""
        files = [self.file_info(f"f{i}", size) for i, size in enumerate(sizes)]
        response = self.prepare_batch(files)
        self.assertEqual(response.status_code, 200, response.text)
        return [f["file_id"] for f in response.json()["data"]["files"]]

    def storage_has(self, sizes_by_id: dict[str, int]) -> None:
        """Make head_object report these files as stored with these sizes."""
        metas = {
            f"{self.receiver_id}/{fid}": {"ContentLength": size}
            for fid, size in sizes_by_id.items()
        }
        self.storage.head_object.side_effect = lambda key: metas.get(key)

    # =============================================================================
    # prepare-batch-upload
    # =============================================================================
    def test_prepare_batch_creates_pending_rows_and_urls(self):
        files = [self.file_info("a", 5), self.file_info("b", 7)]

        response = self.prepare_batch(files)

        self.assertEqual(response.status_code, 200, response.text)
        out = response.json()["data"]["files"]
        self.assertEqual([f["client_ref"] for f in out], ["a", "b"])
        self.assertTrue(all(f["upload_url"] == FAKE_PUT_URL for f in out))
        self.assertEqual(len({f["file_id"] for f in out}), 2)

        for sent, returned in zip(files, out):
            row = db_file(returned["file_id"])
            self.assertIsNotNone(row)
            self.assertEqual(row["status"], FileStatus.PENDING)
            self.assertEqual(row["sender_id"], self.sender_id)
            self.assertEqual(row["receiver_id"], self.receiver_id)
            self.assertEqual(row["file_name"], sent["file_name"])
            self.assertEqual(row["size"], sent["size"])
            self.assertEqual(row["checksum"], sent["checksum"])
            self.assertEqual(
                row["object_key"], f"{self.receiver_id}/{returned['file_id']}"
            )

        self.assertEqual(self.storage.get_put_presigned_url.call_count, 2)

    def test_prepare_batch_single_file(self):
        response = self.prepare_batch([self.file_info("only")])

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()["data"]["files"]), 1)

    def test_prepare_batch_empty_list_is_422(self):
        response = self.prepare_batch([])
        self.assertEqual(response.status_code, 422, response.text)

    def test_prepare_batch_over_20_files_is_422(self):
        response = self.prepare_batch([self.file_info(f"f{i}") for i in range(21)])
        self.assertEqual(response.status_code, 422, response.text)

    def test_prepare_batch_exactly_20_files_is_ok(self):
        response = self.prepare_batch([self.file_info(f"f{i}") for i in range(20)])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(len(response.json()["data"]["files"]), 20)

    def test_prepare_batch_missing_client_ref_is_422(self):
        info = self.file_info("a")
        del info["client_ref"]

        response = self.prepare_batch([info])

        self.assertEqual(response.status_code, 422, response.text)

    def test_prepare_batch_without_auth_header_is_401(self):
        response = self.client.post(
            PREPARE_BATCH_UPLOAD,
            json={"receiver_id": self.receiver_id, "files": [self.file_info("a")]},
        )
        self.assertEqual(response.status_code, 401, response.text)

    def test_prepare_batch_with_invalid_token_is_401(self):
        response = self.prepare_batch([self.file_info("a")], token="not-a-real-token")
        self.assertEqual(response.status_code, 401, response.text)
        self.storage.get_put_presigned_url.assert_not_called()

    def test_prepare_batch_to_unknown_receiver_is_404(self):
        response = self.prepare_batch(
            [self.file_info("a")], receiver_id=str(uuid.uuid4())
        )
        self.assert_not_paired_404(response)

    def test_prepare_batch_to_revoked_receiver_is_404(self):
        set_device_status(self.receiver_id, DeviceStatus.REVOKED)
        self.assert_not_paired_404(self.prepare_batch([self.file_info("a")]))

    def test_prepare_batch_to_unpaired_device_is_404_and_inserts_nothing(self):
        other_id, _ = self.login_new_device()
        response = self.prepare_batch([self.file_info("a")], receiver_id=other_id)
        self.assert_not_paired_404(response)
        with DatabaseConnection() as conn:
            count = conn.execute(
                "SELECT COUNT(*) FROM file WHERE receiver_id=?", (other_id,)
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_prepare_batch_after_pair_revoked_is_404(self):
        set_pair_status(self.sender_id, self.receiver_id, DevicePairStatus.REVOKED)
        self.assert_not_paired_404(self.prepare_batch([self.file_info("a")]))

    def test_prepare_batch_from_revoked_sender_is_403(self):
        set_device_status(self.sender_id, DeviceStatus.REVOKED)
        response = self.prepare_batch([self.file_info("a")])
        self.assertEqual(response.status_code, 403, response.text)

    def test_prepare_batch_with_non_uuid_receiver_is_422(self):
        response = self.prepare_batch([self.file_info("a")], receiver_id="not-a-uuid")
        self.assertEqual(response.status_code, 422, response.text)

    # =============================================================================
    # finish-batch-upload
    # =============================================================================
    def test_finish_batch_marks_all_uploaded(self):
        ids = self.prepared_batch([5, 7])
        self.storage_has({ids[0]: 5, ids[1]: 7})

        response = self.finish_batch(ids)

        self.assertEqual(response.status_code, 200, response.text)
        self.assertCountEqual(response.json()["data"]["file_ids"], ids)
        for fid in ids:
            self.assertEqual(db_file(fid)["status"], FileStatus.UPLOADED)

    def test_finish_batch_subset_only_updates_those(self):
        ids = self.prepared_batch([5, 7])
        self.storage_has({ids[0]: 5})

        response = self.finish_batch([ids[0]])

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(db_file(ids[0])["status"], FileStatus.UPLOADED)
        self.assertEqual(db_file(ids[1])["status"], FileStatus.PENDING)

    def test_finish_batch_one_missing_object_is_409_and_updates_nothing(self):
        ids = self.prepared_batch([5, 7])
        self.storage_has({ids[0]: 5})  # second file never reached storage

        response = self.finish_batch(ids)

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn(ids[1], response.text)
        for fid in ids:
            self.assertEqual(db_file(fid)["status"], FileStatus.PENDING)

    def test_finish_batch_size_mismatch_is_409_and_updates_nothing(self):
        ids = self.prepared_batch([5, 7])
        self.storage_has({ids[0]: 5, ids[1]: 6})

        response = self.finish_batch(ids)

        self.assertEqual(response.status_code, 409, response.text)
        for fid in ids:
            self.assertEqual(db_file(fid)["status"], FileStatus.PENDING)

    def test_finish_batch_unknown_id_is_404(self):
        response = self.finish_batch([str(uuid.uuid4())])
        self.assertEqual(response.status_code, 404, response.text)
        self.storage.head_object.assert_not_called()

    def test_finish_batch_with_one_unknown_id_is_404_and_updates_nothing(self):
        ids = self.prepared_batch([5])
        self.storage_has({ids[0]: 5})

        response = self.finish_batch([ids[0], str(uuid.uuid4())])

        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(db_file(ids[0])["status"], FileStatus.PENDING)

    def test_finish_batch_by_non_sender_is_404(self):
        ids = self.prepared_batch([5])
        self.storage_has({ids[0]: 5})

        response = self.finish_batch(ids, token=self.receiver_token)

        self.assertEqual(response.status_code, 404, response.text)
        self.assertEqual(db_file(ids[0])["status"], FileStatus.PENDING)

    def test_finish_batch_twice_is_404(self):
        ids = self.prepared_batch([5])
        self.storage_has({ids[0]: 5})
        self.assertEqual(self.finish_batch(ids).status_code, 200)

        response = self.finish_batch(ids)

        self.assertEqual(response.status_code, 404, response.text)

    def test_finish_batch_accepts_single_upload_files(self):
        """A file from /prepare-upload can be finished through the batch route."""
        file_id = self.prepare_upload(size=9).json()["data"]["file_id"]
        self.storage_has({file_id: 9})

        response = self.finish_batch([file_id])

        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(db_file(file_id)["status"], FileStatus.UPLOADED)

    def test_finish_batch_empty_list_is_422(self):
        response = self.finish_batch([])
        self.assertEqual(response.status_code, 422, response.text)

    def test_finish_batch_over_100_ids_is_422(self):
        response = self.finish_batch([str(uuid.uuid4()) for _ in range(101)])
        self.assertEqual(response.status_code, 422, response.text)

    def test_finish_batch_with_non_uuid_id_is_422(self):
        response = self.finish_batch(["not-a-uuid"])
        self.assertEqual(response.status_code, 422, response.text)

    def test_finish_batch_with_invalid_token_is_401(self):
        ids = self.prepared_batch([5])
        response = self.finish_batch(ids, token="not-a-real-token")
        self.assertEqual(response.status_code, 401, response.text)

    # =============================================================================
    # Batch round trip
    # =============================================================================
    def test_batch_transfer_round_trip(self):
        ids = self.prepared_batch([3, 4, 5])
        self.storage_has(dict(zip(ids, [3, 4, 5])))
        self.assertEqual(self.finish_batch(ids).status_code, 200)

        pending = self.client.get(CHECK_PENDING, headers=auth(self.receiver_token))
        self.assertCountEqual([f["id"] for f in pending.json()["data"]["files"]], ids)

        download = self.client.get(PREPARE_DOWNLOAD, headers=auth(self.receiver_token))
        self.assertEqual(len(download.json()["data"]["file_objects"]), 3)

        response = self.finish_download(ids)
        self.assertEqual(response.status_code, 200, response.text)
        for fid in ids:
            self.assertEqual(db_file(fid)["status"], FileStatus.DELETED)


if __name__ == "__main__":
    unittest.main()
