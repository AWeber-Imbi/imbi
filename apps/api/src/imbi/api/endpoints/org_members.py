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
from urllib import parse as urlparse

import fastapi
import pydantic

from imbi.api import email as mailer
from imbi.api import models, settings
from imbi.api.auth import local_auth, permissions
from imbi.api.auth import organizations as org_auth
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

#: The role, and the permissions it grants with those of the roles it
#: inherits from, as ``load_principal_permissions`` collects them.
_ROLE_QUERY: typing.LiteralString = """
MATCH (r:Role {{slug: {role_slug}}})
OPTIONAL MATCH (r)-[:INHERITS_FROM*1..]->(ancestor:Role)
WITH r, collect(DISTINCT ancestor) AS ancestors
UNWIND ancestors + [r] AS role
WITH r, role
OPTIONAL MATCH (role)-[:GRANTS]->(perm:Permission)
RETURN coalesce(r.platform, false) AS platform,
       collect(DISTINCT perm.name) AS permissions
"""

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


class MemberInvite(pydantic.BaseModel):
    email: pydantic.EmailStr
    display_name: str = pydantic.Field(min_length=1)
    role_slug: str = pydantic.Field(min_length=1)


class InviteResult(pydantic.BaseModel):
    email: str


def _email(
    context: lifespan.InjectLifespan,
) -> tuple[email_client.EmailClient, email_templates.TemplateManager]:
    # Imported here: the lifespans import the endpoints.
    from imbi.api import lifespans

    return context.get_state(lifespans.email_hook)


def _forbidden(detail: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(status_code=403, detail=detail)


def _check_held(
    auth: permissions.AuthContext, granted: set[str], what: str
) -> None:
    """Refuse when ``granted`` has a permission that the caller does not
    have in the organization. ``auth.permissions`` is narrowed to the
    caller's role there. A platform operator has every permission.

    Raises:
        403: The caller does not have all of ``granted``.

    """
    if auth.is_admin:
        return
    missing = sorted(
        p for p in granted if not permissions.holds(p, auth.permissions)
    )
    if missing:
        raise _forbidden(
            f'{what} has permissions that you do not have: '
            + ', '.join(missing)
        )


async def _check_role(
    db: graph.Graph, auth: permissions.AuthContext, role_slug: str
) -> None:
    """Refuse a role that the caller cannot assign.

    Raises:
        403: The role is a platform role or a service account role, or
            has a permission that the caller does not have.
        404: No such role.

    """
    records = await db.execute(
        _ROLE_QUERY, {'role_slug': role_slug}, ['platform', 'permissions']
    )
    if not records:
        raise fastapi.HTTPException(
            status_code=404, detail=f'Role {role_slug!r} not found'
        )
    if (
        role_slug in _SERVICE_ROLES
        or graph.parse_agtype(records[0]['platform']) is True
    ):
        raise _forbidden(
            f'Only a platform operator can assign role {role_slug!r}'
        )
    granted: typing.Any = graph.parse_agtype(records[0]['permissions'])
    _check_held(
        auth,
        {str(p) for p in typing.cast(list[object], granted or [])},
        f'Role {role_slug!r}',
    )


async def _check_target(
    db: graph.Graph,
    auth: permissions.AuthContext,
    org_slug: str,
    email: str,
) -> None:
    """Refuse a change to the caller's own membership, or to a member
    whose role has a permission that the caller does not have.

    Raises:
        403: See above.

    """
    if auth.user is not None and auth.user.email == email:
        raise _forbidden('You cannot change your own membership')
    _check_held(
        auth,
        await common_permissions.load_principal_permissions(
            db, 'User', 'email', email, org_slug=org_slug
        ),
        f'The role of {email!r}',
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


@org_members_router.post(
    '/members/invite', status_code=202, response_model=InviteResult
)
async def invite_member(
    org_slug: str,
    org_id: org_auth.MemberOrgId,
    data: MemberInvite,
    db: graph.Pool,
    auth: typing.Annotated[permissions.AuthContext, _MANAGE],
    mail: typing.Annotated[
        tuple[email_client.EmailClient, email_templates.TemplateManager],
        fastapi.Depends(_email),
    ],
) -> InviteResult:
    """Invite a user to the organization, or change the role of a
    member.

    A new email gets a new user with no password and no admin rights.
    When ``IMBI_UI_URL`` is set, Imbi sends an email: to a new user, a
    link to set a password (``/reset-password``) when local login is
    enabled, else a welcome email with the login link for SSO; to an
    existing user, a notice that they are a member now. The response
    is the same in all cases.

    Raises:
        403: The role is a platform role or a service account role, or
            the role or the member's current role has a permission that
            the caller does not have, or the email is the caller's.
        404: No such role.

    """
    address = str(data.email)
    await _check_role(db, auth, data.role_slug)
    await _check_target(db, auth, org_slug, address)
    existing = await db.match(models.User, {'email': address})
    if existing:
        await _set_membership(db, org_slug, address, data.role_slug)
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
            if existing:
                await mailer.send_workflow_email(
                    mail[0],
                    to_email=address,
                    subject=f'You are a member of {org_slug} in Imbi',
                    body=(
                        f'You are now a member of the organization '
                        f'{org_slug} in Imbi.\n\n'
                        f'Sign in: {ui_url}/login\n'
                    ),
                    organization_id=org_id,
                    template_name='member_added',
                )
            elif (await local_auth.get_config(db)).enabled:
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
    email = urlparse.unquote(email)
    role_slug = _helpers.extract_role_slug(operations)
    await _check_role(db, auth, role_slug)
    await _check_target(db, auth, org_slug, email)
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
    email = urlparse.unquote(email)
    await _check_target(db, auth, org_slug, email)
    if not await db.execute(
        _REMOVE_MEMBERSHIP_QUERY,
        {'email': email, 'org_slug': org_slug},
        ['removed'],
    ):
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'User {email!r} is not a member of {org_slug!r}',
        )
