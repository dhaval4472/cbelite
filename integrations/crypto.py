"""Encryption for Google OAuth refresh/access tokens.

Tokens are encrypted with Fernet before being written to the database and are
never included in templates, audit entries or logs. In production set
``GOOGLE_TOKEN_ENCRYPTION_KEY`` so rotating ``SECRET_KEY`` does not make stored
tokens unreadable.
"""
import base64
import hashlib

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings


def _key() -> bytes:
    configured = (settings.GOOGLE_TOKEN_ENCRYPTION_KEY or '').strip()
    if configured:
        key = configured.encode('ascii')
    else:
        # Development fallback only. Documented in .env.example.
        digest = hashlib.sha256(settings.SECRET_KEY.encode('utf-8')).digest()
        key = base64.urlsafe_b64encode(digest)
    return key


def encrypt(value: str) -> str:
    if not value:
        return ''
    return Fernet(_key()).encrypt(value.encode('utf-8')).decode('ascii')


def decrypt(value: str) -> str:
    if not value:
        return ''
    try:
        return Fernet(_key()).decrypt(value.encode('ascii')).decode('utf-8')
    except (InvalidToken, ValueError):
        # A rotated key or corrupt value must not expose the ciphertext or
        # crash a sync; the caller treats the connection as needing reconnect.
        return ''
