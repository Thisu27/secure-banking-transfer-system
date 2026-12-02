"""
security.py
-----------
Small credential-hashing helpers shared by the BDB layer (which seeds the
mock users) and the BAS business logic (which verifies logins). Uses only the
Python standard library: PBKDF2-HMAC-SHA256 with a random per-user salt, and
a constant-time comparison to avoid timing side channels.
"""

import hashlib
import hmac
import secrets

PBKDF2_ITERATIONS = 600_000


def new_salt() -> str:
    return secrets.token_hex(16)


def hash_password(password: str, salt: str) -> str:
    digest = hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), bytes.fromhex(salt), PBKDF2_ITERATIONS
    )
    return digest.hex()


def verify_password(password: str, salt: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_password(password, salt), expected_hash)
