"""Per-seller secrets (Phase 11): a seller's Shopify token is stored encrypted in their
seller record, not in our environment (hundreds of sellers can't each have an env var).

Encryption: Fernet (AES-128-CBC + HMAC-SHA256) with SECRETS_KEY from the environment or a
secret manager. The database alone never reveals a token; rotating SECRETS_KEY needs a
re-encrypt (MultiFernet) before the old key is dropped. Generate a key with:
    uv run python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
"""

import os
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken


class SecretsNotConfigured(RuntimeError):
    pass


@lru_cache(maxsize=4)
def _fernet(key: str) -> Fernet:
    return Fernet(key.encode())


def _key() -> str:
    key = os.getenv("SECRETS_KEY", "")
    if not key:
        raise SecretsNotConfigured("SECRETS_KEY is not set: can't store seller secrets")
    return key


def encrypt(plain: str) -> str:
    return _fernet(_key()).encrypt(plain.encode()).decode()


def decrypt(token: str) -> str:
    try:
        return _fernet(_key()).decrypt(token.encode()).decode()
    except InvalidToken as e:
        raise SecretsNotConfigured("a stored secret can't be read with this SECRETS_KEY") from e


def hint(plain: str) -> str:
    """What the portal may show: the last 4 characters."""
    return "…" + plain[-4:] if len(plain) > 8 else "…"
