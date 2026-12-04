"""Multi-Factor Authentication (MFA) endpoints using TOTP (Phase 5).

This module provides TOTP-based two-factor authentication with authenticator
apps like Google Authenticator, Authy, 1Password, etc. Includes backup codes
for account recovery.
"""

import asyncio
import base64
import datetime
import io
import logging
import secrets
import typing

import fastapi
import pydantic
import pyotp
import qrcode

from imbi.api import models, settings
from imbi.api.auth import password, permissions
from imbi.api.auth.totp import (
    FETCH_TOTP_QUERY,
    claim_totp_step,
    fetch_totp_secret,
    verify_totp_code,
)
from imbi.api.endpoints import _helpers
from imbi.api.middleware import rate_limit
from imbi.common import graph
from imbi.common.auth import encryption
from imbi.common.graph import cypher as graph_cypher

LOGGER = logging.getLogger(__name__)

mfa_router = fastapi.APIRouter(prefix='/mfa', tags=['MFA'])

_DELETE_PENDING_TOTP_QUERY: typing.LiteralString = """
MATCH (u:User {{email: {email}}})
      <-[:MFA_FOR]-(t:TOTPSecret)
WHERE NOT coalesce(t.enabled, false)
DETACH DELETE t
"""

_MFA_ENABLED = 'MFA is already enabled; disable it first'


class MFASetupResponse(pydantic.BaseModel):
    """Response model for MFA setup (includes secret and QR code)."""

    secret: str = pydantic.Field(
        ..., description='Base32-encoded TOTP secret (store securely)'
    )
    provisioning_uri: str = pydantic.Field(
        ...,
        description=('TOTP provisioning URI for authenticator apps'),
    )
    backup_codes: list[str] = pydantic.Field(
        ...,
        description='One-time backup codes for account recovery',
    )
    qr_code: str = pydantic.Field(
        ..., description='Base64-encoded PNG QR code image'
    )


class MFAVerifyRequest(pydantic.BaseModel):
    """Request model for MFA code verification."""

    code: str = pydantic.Field(
        ...,
        description='6-digit TOTP code or backup code',
        min_length=6,
    )


class MFAStatusResponse(pydantic.BaseModel):
    """Response model for MFA status."""

    enabled: bool = pydantic.Field(..., description='Whether MFA is enabled')
    backup_codes_remaining: int = pydantic.Field(
        ..., description='Number of unused backup codes'
    )
    has_password: bool = pydantic.Field(
        ...,
        description=(
            'Whether the user has a password; DELETE /mfa/disable '
            'asks for the password if true, else for an MFA code'
        ),
    )


@mfa_router.get('/status', response_model=MFAStatusResponse)
async def get_mfa_status(
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user),
    ],
) -> MFAStatusResponse:
    """Get MFA status for the authenticated user.

    Args:
        auth: Current authenticated user context

    Returns:
        MFA status including enabled flag and backup codes remaining

    """
    # Fetch TOTP secret from graph
    query: typing.LiteralString = """
    MATCH (u:User {{email: {email}}})
          <-[:MFA_FOR]-(t:TOTPSecret)
    RETURN t AS n
    """
    records = await db.execute(
        query,
        {'email': auth.require_user.email},
    )

    has_password = bool(auth.require_user.password_hash)
    totp_data: dict[str, typing.Any] = (
        graph.parse_agtype(records[0]['n']) if records else {}
    )
    if not totp_data.get('enabled', False):
        return MFAStatusResponse(
            enabled=False, backup_codes_remaining=0, has_password=has_password
        )

    backup_codes = totp_data.get('backup_codes', [])
    return MFAStatusResponse(
        enabled=True,
        backup_codes_remaining=len(backup_codes),
        has_password=has_password,
    )


@mfa_router.post(
    '/setup',
    response_model=MFASetupResponse,
    responses={
        409: {
            'description': (
                'MFA is already enabled. Disable MFA first '
                '(DELETE /mfa/disable).'
            ),
        },
    },
)
async def setup_mfa(
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user),
    ],
) -> MFASetupResponse:
    """Setup MFA for the authenticated user (not enabled until
    verified).

    Generates a TOTP secret, QR code, and backup codes. MFA is not
    enabled until the user verifies a code using the /mfa/verify
    endpoint.

    Args:
        auth: Current authenticated user context

    Returns:
        MFA setup data including secret, QR code, and backup codes
        (shown only once)

    Raises:
        HTTPException: 409 if MFA is already enabled. Disable MFA
            first (DELETE /mfa/disable), which needs the password or
            an MFA code.

    """
    email = auth.require_user.email
    # Fast refusal before the expensive work. The check under the lock
    # below is the one that counts.
    existing = await fetch_totp_secret(db, email)
    if existing and existing.get('enabled', False):
        raise fastapi.HTTPException(status_code=409, detail=_MFA_ENABLED)

    auth_settings = settings.get_auth_settings()

    # Generate TOTP secret (base32-encoded)
    secret = pyotp.random_base32()
    totp = pyotp.TOTP(
        secret,
        issuer=auth_settings.mfa_issuer_name,
        interval=auth_settings.mfa_totp_period,
        digits=auth_settings.mfa_totp_digits,
    )

    # Generate provisioning URI for authenticator apps
    provisioning_uri = totp.provisioning_uri(  # pyright: ignore[reportUnknownMemberType]
        name=email,
        issuer_name=auth_settings.mfa_issuer_name,
    )

    # Generate QR code image
    qr = qrcode.QRCode(version=1, box_size=10, border=5)
    qr.add_data(provisioning_uri)
    qr.make(fit=True)

    img = qr.make_image(fill_color='black', back_color='white')
    buffer = io.BytesIO()
    img.save(buffer, format='PNG')  # pyright: ignore[reportCallIssue]
    qr_code_base64 = base64.b64encode(buffer.getvalue()).decode('ascii')

    # Generate 10 backup codes (8-character hex strings)
    backup_codes = [secrets.token_hex(4) for _ in range(10)]
    hashed_backup_codes = await asyncio.gather(
        *(
            asyncio.to_thread(password.hash_password, code)
            for code in backup_codes
        )
    )

    # Encrypt TOTP secret before storage
    encryptor = encryption.TokenEncryption.get_instance()
    totp_secret = models.TOTPSecret(
        secret='',  # Will be set via encryption helper
        enabled=False,  # Not enabled until verified
        backup_codes=hashed_backup_codes,
        created_at=datetime.datetime.now(datetime.UTC),
        last_used=None,
        user=auth.require_user,
    )
    totp_secret.set_encrypted_secret(secret, encryptor)

    async def replace_pending(execute: graph.CypherExecute) -> None:
        """Replace the pending secret, but never an enabled one.

        The delete runs before the check. If a verify enables the
        pending secret first, the secret stays and the setup fails.
        A secret that stays after the delete is thus an enabled one.
        """
        await execute(_DELETE_PENDING_TOTP_QUERY, {'email': email})
        if await execute(FETCH_TOTP_QUERY, {'email': email}):
            raise fastapi.HTTPException(status_code=409, detail=_MFA_ENABLED)
        for stmt in graph_cypher.merge(totp_secret):
            await execute(stmt.cypher, stmt.params)

    # The lock makes concurrent setups for one user run one at a time,
    # so only one TOTPSecret node stays.
    await db.locked(f'mfa-setup:{email}', replace_pending)

    LOGGER.info('MFA setup initiated for user %s', email)

    return MFASetupResponse(
        secret=secret,
        provisioning_uri=provisioning_uri,
        backup_codes=backup_codes,  # Plaintext (shown once)
        qr_code=qr_code_base64,
    )


@mfa_router.post(
    '/verify',
    status_code=204,
    responses={
        409: {
            'model': _helpers.ErrorDetail,
            'description': (
                'MFA is already on, or a new setup replaced the secret, '
                'or MFA was turned on, after the TOTP code was checked.'
            ),
        },
    },
)
@rate_limit.limiter.limit('5/minute')  # type: ignore[untyped-decorator]
async def verify_and_enable_mfa(
    request: fastapi.Request,
    verify_request: MFAVerifyRequest,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user),
    ],
) -> None:
    """Verify TOTP code and enable MFA for the authenticated user.

    This endpoint must be called after /mfa/setup to enable MFA.
    The user must provide a valid TOTP code from their authenticator
    app to prove they have successfully configured it.

    Args:
        verify_request: TOTP code to verify
        auth: Current authenticated user context

    Raises:
        HTTPException: 404 if MFA not setup, 401 if code is invalid,
            409 if MFA is already on, or if a new setup replaced the
            secret, or MFA was turned on, after a TOTP code was checked

    """
    auth_settings = settings.get_auth_settings()

    totp_data = await fetch_totp_secret(db, auth.require_user.email)
    if totp_data is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail='MFA not setup for this user',
        )
    # Reject before the step claim below: a claim here would use up a
    # valid code that the user can then not sign in with.
    if totp_data.get('enabled', False):
        raise fastapi.HTTPException(status_code=409, detail=_MFA_ENABLED)

    step, matched_backup_hash = await verify_totp_code(
        totp_data,
        verify_request.code,
        period=auth_settings.mfa_totp_period,
        digits=auth_settings.mfa_totp_digits,
    )
    invalid_code = fastapi.HTTPException(
        status_code=401, detail='Invalid MFA code'
    )
    if step is None and matched_backup_hash is None:
        raise invalid_code
    # Each write below matches only the secret that the code was
    # checked against. A setup that replaced it after the read must not
    # get enabled with a code for the old secret: that would lock the
    # user out.
    changed = fastapi.HTTPException(
        status_code=409,
        detail='MFA setup changed; scan the new code and verify again',
    )
    # A TOTP code works one time: the code that turns MFA on cannot
    # then sign in.
    if step is not None and not await claim_totp_step(
        db, auth.require_user.email, totp_data.get('id'), step
    ):
        current = await fetch_totp_secret(db, auth.require_user.email)
        if current is None or current.get('id') != totp_data.get('id'):
            raise changed
        raise invalid_code

    now_str = datetime.datetime.now(datetime.UTC).isoformat()
    params = {
        'email': auth.require_user.email,
        'id': totp_data.get('id'),
        'now': now_str,
    }

    # Enable MFA and atomically remove the used backup code. The
    # ``WHERE {used_hash} IN t.backup_codes`` + list-comprehension
    # filter is the race fix (H6): if a parallel verify already
    # consumed this code, the WHERE rejects this query so the SET
    # never fires and the hash can't be reused. We detect that case
    # via the empty result set and surface it as a 401, matching the
    # behavior the user would have seen if they'd raced themselves.
    if matched_backup_hash is not None:
        update_query: typing.LiteralString = """
        MATCH (u:User {{email: {email}}})
              <-[:MFA_FOR]-(t:TOTPSecret {{id: {id}}})
        WHERE {used_hash} IN t.backup_codes
          AND NOT coalesce(t.enabled, false)
        SET t.enabled = true,
            t.last_used = {now},
            t.backup_codes = [c IN t.backup_codes WHERE c <> {used_hash}]
        RETURN size(t.backup_codes) AS remaining
        """
        records = await db.execute(
            update_query,
            params | {'used_hash': matched_backup_hash},
            columns=['remaining'],
        )
        if not records:
            # A parallel verify used the code, or a new setup replaced
            # the secret (its backup codes are new too).
            LOGGER.warning(
                'MFA backup code already consumed for user %s (race)',
                auth.require_user.email,
            )
            raise invalid_code
        LOGGER.info(
            'MFA enabled for user %s (used backup code)',
            auth.require_user.email,
        )
    else:
        update_query2: typing.LiteralString = """
        MATCH (u:User {{email: {email}}})
              <-[:MFA_FOR]-(t:TOTPSecret {{id: {id}}})
        WHERE NOT coalesce(t.enabled, false)
        SET t.enabled = true, t.last_used = {now}
        RETURN t.id AS id
        """
        if not await db.execute(update_query2, params, columns=['id']):
            LOGGER.warning(
                'MFA secret changed during verify for user %s (race)',
                auth.require_user.email,
            )
            raise changed
        LOGGER.info(
            'MFA enabled for user %s',
            auth.require_user.email,
        )


@mfa_router.delete('/disable', status_code=204)
async def disable_mfa(
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.get_current_user),
    ],
    current_password: str | None = fastapi.Body(default=None, embed=True),
    mfa_code: str | None = fastapi.Body(default=None, embed=True),
) -> None:
    """Disable MFA for the authenticated user.

    Disabling MFA requires identity verification:
    - For password-based users: provide current_password
    - For OAuth-only users: provide mfa_code (TOTP or backup code)

    This permanently deletes the TOTP secret and backup codes.

    Args:
        auth: Current authenticated user context
        current_password: User's current password (for
            password-based users)
        mfa_code: MFA code (for OAuth-only users without password)

    Raises:
        HTTPException: 401 if verification fails or neither
            credential provided

    """
    # MFA must actually be enabled to disable it. Checked once, ahead of
    # both verification paths, so the password and OAuth-only flows agree
    # (and so the OAuth path can reuse this fetch).
    totp_data = await fetch_totp_secret(db, auth.require_user.email)
    if totp_data is None or not totp_data.get('enabled', False):
        raise fastapi.HTTPException(status_code=404, detail='MFA not enabled')

    # Verify identity based on account type
    if auth.require_user.password_hash:
        # Password-based user - require password
        if not current_password:
            raise fastapi.HTTPException(
                status_code=401,
                detail='Password required to disable MFA',
            )
        if not await asyncio.to_thread(
            password.verify_password,
            current_password,
            auth.require_user.password_hash,
        ):
            raise fastapi.HTTPException(
                status_code=401, detail='Invalid password'
            )
    else:
        # OAuth-only user - require MFA code as proof of identity
        if not mfa_code:
            raise fastapi.HTTPException(
                status_code=401,
                detail='MFA code required to disable MFA (OAuth-only account)',
            )

        auth_settings = settings.get_auth_settings()
        step, backup_hash = await verify_totp_code(
            totp_data,
            mfa_code,
            period=auth_settings.mfa_totp_period,
            digits=auth_settings.mfa_totp_digits,
        )
        # A TOTP code that signed in cannot also turn MFA off.
        if (step is None and backup_hash is None) or (
            step is not None
            and not await claim_totp_step(
                db, auth.require_user.email, totp_data.get('id'), step
            )
        ):
            raise fastapi.HTTPException(
                status_code=401, detail='Invalid MFA code'
            )

    # Delete TOTP secret
    query: typing.LiteralString = """
    MATCH (u:User {{email: {email}}})
          <-[:MFA_FOR]-(t:TOTPSecret)
    DETACH DELETE t
    """
    await db.execute(
        query,
        {'email': auth.require_user.email},
    )

    LOGGER.info('MFA disabled for user %s', auth.require_user.email)
