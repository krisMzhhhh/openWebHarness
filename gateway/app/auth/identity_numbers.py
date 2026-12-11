"""Authenticated encryption and keyed lookup for local account numbers."""

from __future__ import annotations

import hmac
import secrets

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def mask_id_number(number: str) -> str:
    return "*" * (len(number) - 4) + number[-4:]


class IdentityNumbers:
    def __init__(self, secret: bytes) -> None:
        self._cipher = AESGCM(hmac.digest(secret, b"identity/encryption/v1", "sha256"))
        self._lookup_key = hmac.digest(secret, b"identity/lookup/v1", "sha256")

    def lookup(self, number: str) -> str:
        return hmac.digest(self._lookup_key, number.encode("ascii"), "sha256").hex()

    def encrypt(self, number: str, account_id: str) -> bytes:
        nonce = secrets.token_bytes(12)
        return nonce + self._cipher.encrypt(nonce, number.encode("ascii"), account_id.encode("ascii"))

    def decrypt(self, ciphertext: bytes, account_id: str) -> str:
        return self._cipher.decrypt(ciphertext[:12], ciphertext[12:], account_id.encode("ascii")).decode("ascii")

    def mask(self, ciphertext: bytes, account_id: str) -> str:
        return mask_id_number(self.decrypt(ciphertext, account_id))
