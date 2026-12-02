"""User membership of an organization, managed by its members.

These routes are on ``org_router``: the caller must be a member of the
organization, and ``organization:members:manage`` is checked against
the caller's role in it. A platform operator who is not a member uses
the global ``/users/{email}/organizations`` routes instead.

A member route cannot assign a platform role (``platform = true``) or
the role of an internal service account.
"""

import logging
import typing
from urllib import parse as urlparse

import fastapi
import pydantic

from imbi.api import email as mailer
from imbi.api import models, settings
from imbi.api.auth import local_auth, permissions
from imbi.api.email import client as email_client
from imbi.api.email import templates as email_templates
from imbi.api.endpoints import _helpers, users
from imbi.common import graph, lifespan
from imbi.common import patch as json_patch
from imbi.common.auth import permissions as common_permissions

LOGGER = logging.getLogger(__name__)

org_members_router = fastapi.APIRouter(tags=['Organizations'])

_MANAGE = fastapi.Depends(
    permissions.require_permission('organization:members:manage')
)

#: The roles of the service accounts of Imbi's own services.
_SERVICE_ROLES = frozenset(
    {
        common_permissions.SCHEDULER_ACCOUNT,
        common_permissions.GATEWAY_ACCOUNT,
        common_permissions.WORKFLOWS_ACCOUNT,
        common_permissions.ASSISTANT_ACCOUNT,
        common_permissions.SLACKBOT_ACCOUNT,
    }
)

_ROLE_QUERY: typing.LiteralString = (
    'MATCH (r:Role {{slug: {role_slug}}})'
    ' RETURN coalesce(r.platform, false) AS platform'
)

_SET_MEMBERSHIP_QUERY: typing.LiteralString = """
MATCH (u:User {{email: {email}}}), (o:Organization {{slug: {org_slug}}})
MERGE (u)-[m:MEMBER_OF]->(o)
SET m.role = {role_slug}
RETURN u.email AS email
"""

_REMOVE_MEMBERSHIP_QUERY: typing.LiteralString = """
MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->
      (:Organization {{slug: {org_slug}}})
DELETE m
RETURN 1 AS removed
"""


class MemberAdd(pydantic.BaseModel):
    email: pydantic.EmailStr
    role_slug: str = pydantic.Field(min_length=1)


class MemberInvite(MemberAdd):
    display_name: str = pydantic.Field(min_length=1)


class InviteResult(pydantic.BaseModel):
    email: str
    #: Whether the invite made a new user.
    created: bool


def _email(
    context: lifespan.InjectLifespan,
) -> tuple[email_client.EmailClient, email_templates.TemplateManager]:
    # Imported here: the lifespans import the endpoints.
    from imbi.api import lifespans

    return context.get_state(lifespans.email_hook)


async def _check_role(db: graph.Graph, role_slug: str) -> None:
    """Refuse a role that a member route cannot assign.

    Raises:
        403: The role is a platform role or a service account role.
        404: No such role.

    """
    records = await db.execute(
        _ROLE_QUERY, {'role_slug': role_slug}, ['platform']
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Role {role_slug!r} not found'
        )
    if (
        role_slug in _SERVICE_ROLES
        or graph.parse_agtype(records[0]['platform']) is True
    ):
        raise fastapi.HTTPException(
            status_code=403,
            detail=f'Only a platform operator can assign role {role_slug!r}',
        )


async def _set_membership(
    db: graph.Graph, org_slug: str, email: str, role_slug: str
) -> None:
    """Make the user a member with ``role_slug``, or change the role.

    Raises:
        404: No such user.

    """
    if not await db.execute(
        _SET_MEMBERSHIP_QUERY,
        {'email': email, 'org_slug': org_slug, 'role_slug': role_slug},
        ['email'],
    ):
        raise fastapi.HTTPException(
            status_code=404, detail=f'User {email!r} not found'
        )


@org_members_router.post('/members', status_code=204)
async def add_member(
    org_slug: str,
    data: MemberAdd,
    db: graph.Pool,
    _auth: typing.Annotated[permissions.AuthContext, _MANAGE],
) -> None:
    """Add an existing user to the organization, or change their role.

    Raises:
        403: The role is a platform role or a service account role.
        404: No such user or role.

    """
    await _check_role(db, data.role_slug)
    await _set_membership(db, org_slug, str(data.email), data.role_slug)


@org_members_router.post(
    '/members/invite', status_code=201, response_model=InviteResult
)
async def invite_member(
    org_slug: str,
    data: MemberInvite,
    db: graph.Pool,
    auth: typing.Annotated[permissions.AuthContext, _MANAGE],
    mail: typing.Annotated[
        tuple[email_client.EmailClient, email_templates.TemplateManager],
        fastapi.Depends(_email),
    ],
) -> InviteResult:
    """Invite a user to the organization.

    A new email gets a new user with no password and no admin rights.
    When ``IMBI_UI_URL`` is set, the user also gets an email: with
    local login enabled, a password reset link to set a password
    (``/reset-password``); else a welcome email with the login link
    for SSO. An existing user only gets the membership.

    Raises:
        403: The role is a platform role or a service account role.
        404: No such role.

    """
    await _check_role(db, data.role_slug)
    address = str(data.email)
    if await db.match(models.User, {'email': address}):
        await _set_membership(db, org_slug, address, data.role_slug)
        return InviteResult(email=address, created=False)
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
            if (await local_auth.get_config(db)).enabled:
                await mailer.send_password_reset(
                    *mail,
                    db,
                    username=address,
                    email=address,
                    display_name=data.display_name,
                    reset_url_base=f'{ui_url}/reset-password',
                )
            else:
                await mailer.send_welcome_email(
                    *mail,
                    username=address,
                    email=address,
                    display_name=data.display_name,
                    login_url=f'{ui_url}/login',
                )
        except Exception:  # noqa: BLE001 - the user exists; mail is extra
            LOGGER.warning('Invite email to %s failed', address, exc_info=True)
    return InviteResult(email=address, created=True)


@org_members_router.patch('/members/{email}', status_code=204)
async def update_member_role(
    org_slug: str,
    email: str,
    operations: list[json_patch.PatchOperation],
    db: graph.Pool,
    _auth: typing.Annotated[permissions.AuthContext, _MANAGE],
) -> None:
    """Change the role of a member with one JSON Patch ``replace`` of
    ``/role_slug``.

    Raises:
        400: The patch is not valid.
        403: The role is a platform role or a service account role.
        404: No such role, or the user is not a member.

    """
    role_slug = _helpers.extract_role_slug(operations)
    await _check_role(db, role_slug)
    await _helpers.update_membership_role(
        db,
        principal_label='User',
        principal_match_prop='email',
        principal_value=urlparse.unquote(email),
        org_slug=org_slug,
        role_slug=role_slug,
    )


@org_members_router.delete('/members/{email}', status_code=204)
async def remove_member(
    org_slug: str,
    email: str,
    db: graph.Pool,
    _auth: typing.Annotated[permissions.AuthContext, _MANAGE],
) -> None:
    """Remove a user from the organization.

    Raises:
        404: The user is not a member.

    """
    email = urlparse.unquote(email)
    if not await db.execute(
        _REMOVE_MEMBERSHIP_QUERY,
        {'email': email, 'org_slug': org_slug},
        ['removed'],
    ):
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'User {email!r} is not a member of {org_slug!r}',
        )
