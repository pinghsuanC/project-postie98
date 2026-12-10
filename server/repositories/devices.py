import sqlite3
import uuid

from db.database_connection import DatabaseConnection
from enums import (
    DevicePairStatus,
    DeviceStatus,
    FileStatus,
    PairingRequestStatus,
    SessionStatus,
)
from exceptions import DeviceAlreadyExists, DeviceHasUnfinishedFiles


def insert_device(name, public_key, fingerprint, platform) -> str:
    """
    Inserts a new device into the devices table.
    public_key hashed
    """

    try:
        with DatabaseConnection() as conn:
            device_id = str(uuid.uuid7())
            conn.execute(
                "INSERT INTO device_info (id, name, public_key, fingerprint, platform, status) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    device_id,
                    name,
                    public_key,
                    fingerprint,
                    platform,
                    DeviceStatus.ACTIVE.value,
                ),
            )
    except sqlite3.IntegrityError as e:
        if "UNIQUE" in str(e):
            raise DeviceAlreadyExists() from e
        raise  # some other constraint: let it go up unchanged
    return device_id


def get_device_by_id(device_id: str) -> dict | None:
    """Get device row by device id."""
    row = None
    with DatabaseConnection() as conn:
        row = conn.execute(
            "SELECT * FROM device_info WHERE id=?",
            (device_id,),
        ).fetchone()
    return dict(row) if row else None


def get_device_by_public_key(public_key) -> dict | None:
    """
    Get device row by public key
    """
    row = None
    with DatabaseConnection() as conn:
        row = conn.execute(
            "SELECT * FROM device_info WHERE public_key=?",
            (public_key,),
        ).fetchone()
    return dict(row) if row else None


def unregister_device(device_id: str) -> None:
    """
    Revoke a device and everything relevant.
    Raises DeviceHasUnfinishedFiles (and changes nothing) if a file it sends or
    receives is still pending or uploaded.
    """
    with DatabaseConnection() as conn:
        # Take the write lock before checking files, so no upload can start in between.
        conn.execute("BEGIN IMMEDIATE")

        unfinished = conn.execute(
            "SELECT 1 FROM file WHERE (sender_id=:me OR receiver_id=:me) "
            "AND status IN (:pending, :uploaded) LIMIT 1",
            {
                "me": device_id,
                "pending": FileStatus.PENDING.value,
                "uploaded": FileStatus.UPLOADED.value,
            },
        ).fetchone()
        if unfinished:
            raise DeviceHasUnfinishedFiles()

        # Keep the row for history, but drop what identifies the device.
        conn.execute(
            "UPDATE device_info SET status=?, fingerprint=NULL, public_key=NULL "
            "WHERE id=?",
            (DeviceStatus.REVOKED.value, device_id),
        )
        conn.execute(
            "UPDATE session SET status=? WHERE device_id=? AND status=?",
            (SessionStatus.REVOKED.value, device_id, SessionStatus.ACTIVE.value),
        )
        conn.execute(
            "UPDATE device_pair SET status=:revoked "
            "WHERE (device_1_id=:me OR device_2_id=:me) AND status=:active",
            {
                "me": device_id,
                "revoked": DevicePairStatus.REVOKED.value,
                "active": DevicePairStatus.ACTIVE.value,
            },
        )
        conn.execute(
            "UPDATE pairing_request SET status=? WHERE device_1_id=? AND status=?",
            (
                PairingRequestStatus.REJECTED.value,
                device_id,
                PairingRequestStatus.PENDING.value,
            ),
        )
        conn.execute("DELETE FROM auth_challenge WHERE device_id=?", (device_id,))
