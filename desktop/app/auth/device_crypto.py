import base64
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

# Anchored to this file (desktop/device_key.pem), not the working directory, so a
# scheduled run (which may start in System32) finds the same key.
PRIVATE_KEY_FILE = Path(__file__).resolve().parents[2] / "device_key.pem"


class DeviceCrypto:
    def __init__(self):
        # load or create on start up
        self.key_path = PRIVATE_KEY_FILE
        self.private_key = self._load_or_create_private_key_pem()

    def _load_or_create_private_key_pem(self) -> Ed25519PrivateKey:
        # private key is stored in a file, if it doesn't exist, generate a new one and save it

        # Load from file if it exists
        if self.key_path.is_file():
            key = serialization.load_pem_private_key(
                self.key_path.read_bytes(), password=None
            )
            if not isinstance(key, Ed25519PrivateKey):
                raise ValueError("device_key.pem is not an Ed25519 key")
            return key

        # Generate a new Ed25519 private key
        private_key = Ed25519PrivateKey.generate()
        self.key_path.write_bytes(
            private_key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.PKCS8,
                encryption_algorithm=serialization.NoEncryption(),
            )
        )
        return private_key

    def get_public_key(self) -> str:

        # Get the public key from the private key
        public_key = self.private_key.public_key()

        # Serialize the public key to PEM format
        public_pem = public_key.public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        ).decode()
        return public_pem

    @staticmethod
    def delete_key() -> None:
        """Remove the private key file; the next DeviceCrypto() generates a fresh one."""
        PRIVATE_KEY_FILE.unlink(missing_ok=True)

    def sign(self, challenge: str) -> str:
        signature = self.private_key.sign(challenge.encode())
        signature_b64 = base64.b64encode(signature).decode()
        return signature_b64
