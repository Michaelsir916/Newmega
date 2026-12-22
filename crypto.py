"""Symmetric encryption for secrets stored in the database (session strings, MEGA passwords)."""
from cryptography.fernet import Fernet


class Crypto:
    def __init__(self, key: str):
        try:
            self._f = Fernet(key.encode())
        except Exception as exc:  # bad key format
            raise SystemExit(
                "ENCRYPTION_KEY is not a valid Fernet key. Generate one with: python gen_key.py"
            ) from exc

    def enc(self, text: str) -> str:
        return self._f.encrypt(text.encode()).decode()

    def dec(self, token: str) -> str:
        return self._f.decrypt(token.encode()).decode()
