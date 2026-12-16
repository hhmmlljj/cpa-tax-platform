"""Field-level encryption for SSNs, EINs and bank numbers.

The key comes from CPA_TAX_FIELD_KEY (a Fernet key). Tests and local
development generate a throwaway key; production must set the variable
(and, later, move to a KMS-managed key with rotation).
"""

from __future__ import annotations

import hashlib
import hmac
import os
from functools import lru_cache

from cryptography.fernet import Fernet


@lru_cache(maxsize=1)
def _fernet() -> Fernet:
    key = os.environ.get("CPA_TAX_FIELD_KEY")
    if not key:
        if os.environ.get("CPA_TAX_ENV", "dev") == "production":
            raise RuntimeError("CPA_TAX_FIELD_KEY must be set in production")
        key = Fernet.generate_key().decode()
        os.environ["CPA_TAX_FIELD_KEY"] = key
    return Fernet(key.encode())


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token: str) -> str:
    return _fernet().decrypt(token.encode()).decode()


def last4(value: str) -> str:
    digits = "".join(ch for ch in value if ch.isdigit())
    return digits[-4:]


def hash_token(token: str) -> str:
    return hmac.new(b"cpa-tax-api-token", token.encode(), hashlib.sha256).hexdigest()


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${digest.hex()}"


def verify_password(password: str, stored: str | None) -> bool:
    if not stored or not stored.startswith("scrypt$"):
        return False
    _, salt_hex, digest_hex = stored.split("$")
    digest = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt_hex), n=2**14, r=8, p=1)
    return hmac.compare_digest(digest.hex(), digest_hex)
