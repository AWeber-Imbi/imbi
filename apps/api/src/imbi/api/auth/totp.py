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
) -> tuple[int | None, str | None]:
    """Verify *code* against a ``TOTPSecret`` node's secret + backup codes.

    Returns ``(step, matched_backup_hash)``; the code is valid when one
    of them is not ``None``. ``step`` is the TOTP time step that the
    code is for: the previous, the current, or the next, for clock
    drift. ``matched_backup_hash`` is the stored hash that a backup
    code matched.

    This does NOT write any state. A caller that accepts a TOTP code
    claims its step with :func:`claim_totp_step`, so that the code
    works one time only (RFC 6238 section 5.2). A caller that accepts a
    backup code owns its atomic removal (H6). A submitted code can
    match at most one backup hash (codes are distinct random values),
    so a matched hash that subsequently loses the consume race is a
    plain auth failure: there is no second hash to fall through to.
    """
    secret = decrypt_totp_secret(totp_data['secret'])
    totp = pyotp.TOTP(secret, interval=period, digits=digits)
    now = totp.timecode(datetime.datetime.now(datetime.UTC))
    for step in (now - 1, now, now + 1):
        if strings_equal(code, totp.generate_otp(step)):
            return step, None
    backup_codes = typing.cast(
        'list[str]', totp_data.get('backup_codes') or []
    )
    for backup_hash in backup_codes:
        if await asyncio.to_thread(
            password.verify_password, code, backup_hash
        ):
            return None, backup_hash
    return None, None


# The WHERE and the SET are one statement, so of 2 requests with the
# same code, only 1 gets a row back. The match on the secret ID makes
# sure that the step goes on the secret that the code was checked
# against, not on a secret that a new setup put in its place. The
# coalesce keeps a secret that has no ID, if one exists, usable.
_CLAIM_TOTP_STEP: typing.LiteralString = """
MATCH (u:User {{email: {email}}})<-[:MFA_FOR]-(t:TOTPSecret)
WHERE coalesce(t.id, '') = coalesce({id}, '')
  AND coalesce(t.last_used_step, -1) < {step}
SET t.last_used = {now}, t.last_used_step = {step}
RETURN t.last_used_step AS step
"""


async def claim_totp_step(
    db: graph.Graph, email: str, secret_id: str | None, step: int
) -> bool:
    """Record that the TOTP code of ``step`` was used.

    ``secret_id`` is the ID of the secret that the code was checked
    against. Return False when that code, or a later one, was used
    before, or when that secret is gone: the caller then refuses the
    code.
    """
    return bool(
        await db.execute(
            _CLAIM_TOTP_STEP,
            {
                'email': email,
                'id': secret_id,
                'step': step,
                'now': datetime.datetime.now(datetime.UTC).isoformat(),
            },
            columns=['step'],
        )
    )
