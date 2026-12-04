"""Shared TOTP / MFA secret verification helpers.

The login flow (``endpoints/auth.py``) and the MFA enable/disable flows
(``endpoints/mfa.py``) each fetched the user's ``TOTPSecret`` node,
decrypted it, and verified a submitted TOTP or backup code with
byte-identical code. This module is the single home for the fetch +
decrypt + verify steps.

State mutation stays at the call sites because it differs per flow: the
login backup path atomically removes the used code (H6) without
touching ``enabled``; the enable path sets ``enabled``/``last_used`` and
removes the used code; the disable path verifies only and then deletes
the whole secret.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import typing

import fastapi
import pyotp
from pyotp.utils import strings_equal

from imbi.api.auth import password
from imbi.common import graph
from imbi.common.auth import encryption

LOGGER = logging.getLogger(__name__)

FETCH_TOTP_QUERY: typing.LiteralString = """
MATCH (u:User {{email: {email}}})
      <-[:MFA_FOR]-(t:TOTPSecret)
RETURN t AS n
"""


async def fetch_totp_secret(
    db: graph.Graph,
    email: str,
) -> dict[str, typing.Any] | None:
    """Return the user's parsed ``TOTPSecret`` node, or None if absent."""
    records = await db.execute(FETCH_TOTP_QUERY, {'email': email})
    if not records:
        return None
    return typing.cast(
        'dict[str, typing.Any]', graph.parse_agtype(records[0]['n'])
    )


def decrypt_totp_secret(encrypted_secret: str) -> str:
    """Decrypt a stored TOTP secret, raising HTTP 500 on failure."""
    encryptor = encryption.TokenEncryption.get_instance()
    try:
        secret = encryptor.decrypt(encrypted_secret)
        if secret is None:
            raise ValueError('Decryption returned None')
    except (ValueError, TypeError) as err:
        LOGGER.error('Failed to decrypt TOTP secret: %s', err)
        raise fastapi.HTTPException(
            status_code=500,
            detail='Failed to decrypt MFA secret',
        ) from err
    return secret


async def verify_totp_code(
    totp_data: dict[str, typing.Any],
    code: str,
    *,
    period: int,
    digits: int,
) -> tuple[bool, str | None]:
    """Verify *code* against a ``TOTPSecret`` node's secret + backup codes.

    Returns ``(is_valid, matched_backup_hash)``. ``matched_backup_hash``
    is the stored hash that a backup code matched, or ``None`` for a TOTP
    match (or no match at all).

    This does NOT consume the backup code or write any state — callers
    own the atomic removal (H6) and any ``enabled``/``last_used`` writes.
    A submitted code can match at most one backup hash (codes are
    distinct random values), so a matched hash that subsequently loses
    the consume race is a plain auth failure: there is no second hash to
    fall through to.
    """
    if (
        totp_time_step(totp_data, code, period=period, digits=digits)
        is not None
    ):
        return True, None
    backup_hash = await match_backup_code(totp_data, code)
    return backup_hash is not None, backup_hash


def totp_time_step(
    totp_data: dict[str, typing.Any],
    code: str,
    *,
    period: int,
    digits: int,
) -> int | None:
    """Return the time step that *code* is the TOTP code of, or None.

    The previous, the current, and the next step are accepted, for
    clock drift. A caller that must refuse a used code (RFC 6238
    section 5.2) stores the step and accepts only a larger one.
    """
    secret = decrypt_totp_secret(totp_data['secret'])
    totp = pyotp.TOTP(secret, interval=period, digits=digits)
    now = totp.timecode(datetime.datetime.now(datetime.UTC))
    for step in (now - 1, now, now + 1):
        if strings_equal(code, totp.generate_otp(step)):
            return step
    return None


async def match_backup_code(
    totp_data: dict[str, typing.Any], code: str
) -> str | None:
    """Return the stored backup-code hash that *code* matches, or None."""
    backup_codes = typing.cast(
        'list[str]', totp_data.get('backup_codes') or []
    )
    for backup_hash in backup_codes:
        if await asyncio.to_thread(
            password.verify_password, code, backup_hash
        ):
            return backup_hash
    return None
