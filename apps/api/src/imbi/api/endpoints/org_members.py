"""User membership of an organization, managed by its members.

These routes are on ``org_router``: the caller must be a member of the
organization, and ``organization:members:manage`` is checked against
the caller's role in it. A platform operator who is not a member uses
the global ``/users/{email}/organizations`` routes instead.

A member route cannot assign a platform role (``platform = true``) or
the role of an internal service account. A caller who is not a platform
operator cannot assign a role that has a permission which the caller
does not have in the organization. The same rule applies to the current
role of a member that the caller changes or removes. A caller cannot
change or remove their own membership.

The invite is the only way to add a member. Its response is the same
whether the email has an account or not, so that it does not tell a
caller which accounts exist.
"""

import logging
import typing

import fastapi
import pydantic

from imbi.api import email as mailer
from imbi.api import models, realtime, settings
from imbi.api.auth import local_auth, permissions
from imbi.api.auth import organizations as org_auth
from imbi.api.endpoints import _helpers, users
from imbi.common import email as common_email
from imbi.common import graph
from imbi.common import patch as json_patch

LOGGER = logging.getLogger(__name__)

org_members_router = fastapi.APIRouter(
    tags=['Organizations'],
    dependencies=[fastapi.Depends(realtime.publishes_permissions)],
)

_MANAGE = fastapi.Depends(
    permissions.require_permission('organization:members:manage')
)


class MemberInvite(pydantic.BaseModel):
    email: pydantic.EmailStr
    display_name: str = pydantic.Field(min_length=1)
    role_slug: str = pydantic.Field(min_length=1)


class InviteResult(pydantic.BaseModel):
    email: str


_HAS_IDENTITY: typing.LiteralString = """
MATCH (u:User {{email: {email}}})
OPTIONAL MATCH (u)-[:HAS_IDENTITY]->(c:IdentityConnection)
OPTIONAL MATCH (oi:OAuthIdentity)-[:OAUTH_IDENTITY]->(u)
RETURN count(c) + count(oi) AS identities
"""


async def _has_identity(db: graph.Graph, email: str) -> bool:
    """True when the user has a linked SSO or OAuth identity record,
    also one with an empty subject."""
    rows = await db.execute(_HAS_IDENTITY, {'email': email}, ['identities'])
    return bool(rows) and bool(graph.parse_agtype(rows[0]['identities']))


@org_members_router.post(
    '/members/invite', status_code=202, response_model=InviteResult
)
async def invite_member(
    org_slug: str,
    org_id: org_auth.MemberOrgId,
    data: MemberInvite,
    db: graph.Pool,
    auth: typing.Annotated[permissions.AuthContext, _MANAGE],
    email_client: mailer.InjectEmailClient,
    templates: mailer.InjectTemplateManager,
) -> InviteResult:
    """Invite a user to the organization, or change the role of a
    member.

    A new email gets a new user with no password and no admin rights.
    When ``IMBI_UI_URL`` is set, Imbi sends an email: to a new user, a
    link to set a password (``/reset-password``) when local login is
    enabled, else a welcome email with the login link for SSO; to an
    existing user, a notice that they are a member now, or the link to
    set a password when the user has no password, no linked SSO
    identity, and local login is enabled. The response is the same in
    all cases.

    Raises:
        403: The role is a platform role or a service account role, or
            the role or the member's current role has a permission that
            the caller does not have, or the email is the caller's.
        404: No such role.

    """
    address = str(data.email)
    await org_auth.check_assignable_role(db, auth, data.role_slug)
    await org_auth.check_member_target(
        db, auth, org_slug, 'User', 'email', address
    )
    existing = await db.match(models.User, {'email': address})
    if existing:
        await _helpers.set_user_membership(
            db, address, org_slug, data.role_slug
        )
    else:
        await users.create_user(
            models.UserCreate(
                email=data.email,
                display_name=data.display_name,
                organization_slug=org_slug,
                role_slug=data.role_slug,
            ),
            db,
            auth,
        )
    ui_url = settings.get_server_config().ui_url
    if ui_url:
        try:
            # A new account, or one with no password and no SSO identity
            # (its first setup email failed), gets a link to set a
            # password. An SSO-only account does not: a local password
            # would bypass its identity provider.
            set_password = (
                not existing
                or (
                    not existing[0].password_hash
                    and not await _has_identity(db, address)
                )
            ) and (await local_auth.get_config(db)).enabled
            if set_password:
                await mailer.send_password_reset(
                    email_client,
                    templates,
                    db,
                    username=address,
                    email=address,
                    display_name=(
                        existing[0].display_name
                        if existing
                        else data.display_name
                    ),
                    reset_url_base=f'{ui_url}/reset-password',
                )
            elif existing:
                await mailer.send_content_email(
                    email_client,
                    templates,
                    to_email=address,
                    content=common_email.EmailContent(
                        subject=f'You are a member of {org_slug} in Imbi',
                        label='Account',
                        body=(
                            'You are now a member of the organization '
                            f'{org_slug} in Imbi.'
                        ),
                        action_label='Sign in',
                        action_url=f'{ui_url}/login',
                        reason='You got this email because an admin of '
                        f'{org_slug} added you.',
                    ),
                    organization_id=org_id,
                    template_name='member_added',
                )
            else:
                await mailer.send_welcome_email(
                    email_client,
                    templates,
                    username=address,
                    email=address,
                    display_name=data.display_name,
                    login_url=f'{ui_url}/login',
                )
        except Exception:  # noqa: BLE001 - the user exists; mail is extra
            LOGGER.warning('Invite email to %s failed', address, exc_info=True)
    return InviteResult(email=address)


@org_members_router.patch('/members/{email}', status_code=204)
async def update_member_role(
    org_slug: str,
    email: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    auth: typing.Annotated[permissions.AuthContext, _MANAGE],
) -> None:
    """Change the role of a member with one JSON Patch ``replace`` of
    ``/role_slug``.

    Raises:
        400: The patch is not valid.
        403: The role is a platform role or a service account role, or
            the new or the current role has a permission that the
            caller does not have, or the member is the caller.
        404: No such role, or the user is not a member.

    """
    role_slug = _helpers.extract_role_slug(operations)
    await org_auth.check_assignable_role(db, auth, role_slug)
    await org_auth.check_member_target(
        db, auth, org_slug, 'User', 'email', email
    )
    await _helpers.update_membership_role(
        db,
        principal_label='User',
        principal_match_prop='email',
        principal_value=email,
        org_slug=org_slug,
        role_slug=role_slug,
    )


@org_members_router.delete('/members/{email}', status_code=204)
async def remove_member(
    org_slug: str,
    email: str,
    db: graph.Pool,
    auth: typing.Annotated[permissions.AuthContext, _MANAGE],
) -> None:
    """Remove a user from the organization.

    Raises:
        403: The member's role has a permission that the caller does
            not have, or the member is the caller.
        404: The user is not a member.

    """
    await org_auth.check_member_target(
        db, auth, org_slug, 'User', 'email', email
    )
    if not await _helpers.remove_user_membership(db, email, org_slug):
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'User {email!r} is not a member of {org_slug!r}',
        )
