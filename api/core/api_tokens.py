# Copyright 2026 Octoprox Authors
# SPDX-License-Identifier: Apache-2.0

"""Personal access token secrets: how one is minted, hashed and recognised.

A token is ``octo_`` followed by 43 URL-safe characters (32 random bytes).
The prefix lets the auth dependency tell a token from a JWT without trying
to decode it, and lets secret scanners match the format. Only the SHA-256
of the whole string is stored; a lookup hashes what the client sent and
compares, so a database dump does not hand out working tokens.

An app connection (api.oauth) holds an access token of this format and a
refresh token, ``octr_`` and 43 more, stored as hashes alike. Each refresh
rotates both to a pair drawn from the refresh token under a key of the
install's own, so the same refresh token presented again gives the same pair.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

TOKEN_PREFIX = "octo_"
REFRESH_PREFIX = "octr_"
# What a token list shows of each token: enough to tell them apart, not
# enough to use. The prefix plus the first 7 random characters.
DISPLAY_PREFIX_LENGTH = len(TOKEN_PREFIX) + 7
# The HKDF label of the key refresh tokens rotate under, so it is a key of its own beside the session JWTs'.
_ROTATION_KEY_INFO = b"octoprox-app-refresh-rotation-v1"


def generate_token() -> tuple[str, str, str]:
    """Mint a token. Returns ``(secret, hash, display_prefix)``."""
    secret = TOKEN_PREFIX + secrets.token_urlsafe(32)
    return secret, hash_token(secret), secret[:DISPLAY_PREFIX_LENGTH]


def hash_token(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def looks_like_token(bearer: str) -> bool:
    """Whether a bearer value is a personal access token rather than a JWT."""
    return bearer.startswith(TOKEN_PREFIX)


def generate_refresh_token() -> tuple[str, str]:
    """Mint an app connection's first refresh token. Returns ``(secret, hash)``."""
    secret = REFRESH_PREFIX + secrets.token_urlsafe(32)
    return secret, hash_token(secret)


def rotation_key(secret: str) -> bytes:
    """The key refresh tokens rotate under, drawn from ``secret`` (the install's ``jwt_secret``) for that use alone."""
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=_ROTATION_KEY_INFO).derive(secret.encode())


def rotated_pair(key: bytes, refresh_secret: str) -> tuple[str, str]:
    """The access and refresh secrets ``refresh_secret`` rotates to under ``key``: drawn from it, so it gives the same
    pair each time it is presented."""
    return TOKEN_PREFIX + _drawn(key, b"access:", refresh_secret), REFRESH_PREFIX + _drawn(key, b"refresh:", refresh_secret)


def _drawn(key: bytes, label: bytes, secret: str) -> str:
    """43 URL-safe characters drawn from ``secret`` under ``key`` for ``label``, as random as a minted token's."""
    digest = hmac.new(key, label + secret.encode("utf-8"), hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
