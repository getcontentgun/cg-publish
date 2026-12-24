import base64
import hashlib
import hmac
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

CONTEXT = b"contentgun-publish channel tokens v1"
NONCE_BYTES = 12


class SealError(Exception):
    """A sealed token that does not open: sealed with another key, for another tenant, or
    damaged."""


class Vault:
    """Seals the tokens of the channels with AES-256-GCM, under a key derived from TOKEN_KEY. The
    tenant is authenticated along with the token, so a sealed token opens for its tenant only."""

    def __init__(self, token_key: str):
        secret = token_key.strip().encode("utf-8")
        self._cipher = AESGCM(hmac.new(secret, CONTEXT, hashlib.sha256).digest())

    def seal(self, tenant: str, token: str) -> str:
        nonce = os.urandom(NONCE_BYTES)
        sealed = self._cipher.encrypt(nonce, token.encode("utf-8"), tenant.encode("utf-8"))
        return base64.urlsafe_b64encode(nonce + sealed).decode("ascii")

    def open(self, tenant: str, sealed: str) -> str:
        try:
            data = base64.urlsafe_b64decode(sealed)
            token = self._cipher.decrypt(
                data[:NONCE_BYTES], data[NONCE_BYTES:], tenant.encode("utf-8")
            )
        except (InvalidTag, ValueError):
            raise SealError(f"The stored token of tenant {tenant!r} does not open.") from None
        return token.decode("utf-8")
