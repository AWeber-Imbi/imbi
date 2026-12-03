"""Password hashing utilities using Argon2id.

Now a re-export of :mod:`imbi.common.auth.password`: API-key secrets
are verified with the same hasher from the shared auth path, so the
implementation moved to imbi-common. The names stay here because
local-auth, MFA, and the user endpoints import them from this module.
"""

import hashlib

from imbi.common.auth.password import (
    hash_password,
    needs_rehash,
    verify_password,
)

__all__ = [
    'hash_password',
    'needs_rehash',
    'reset_token_hash',
    'verify_password',
]


def reset_token_hash(token: str) -> str:
    """The SHA-256 hex digest of a password reset token. The graph keeps
    only this; the email carries the token. A token has 256 random bits,
    so a fast hash is sufficient."""
    return hashlib.sha256(token.encode()).hexdigest()
