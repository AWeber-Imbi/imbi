"""Injected resources and the ownership rule.

Authentication is entirely :mod:`imbi.common.auth.permissions` -- the same
bearer handling, the same graph-resolved permissions, the same
``require_permission`` as imbi-api. What is local to this member is
authorization *over a task*, which the PRD states as: a caller manages the
tasks they created, and anything else needs ``scheduled_task:admin``.
A caller sees only the tasks of the organizations that they are a member
of (:class:`Scope`).
"""

import dataclasses
import typing

import fastapi

from imbi.common import graph
from imbi.common.auth import permissions
from imbi.scheduler import lifespans, models, store

#: Every permission this service checks. Named here so the routes read as the
#: PRD table does, and so a typo is an import error rather than a 403.
READ = 'scheduled_task:read'
CREATE = 'scheduled_task:create'
WRITE = 'scheduled_task:write'
DELETE = 'scheduled_task:delete'
RUN = 'scheduled_task:run'
ADMIN = 'scheduled_task:admin'

# Each injected resource is declared beside the lifespan hook that opens it,
# so there is one dependency identity per resource. A second alias here would
# mean a test overriding one of them silently misses routes wired to the other.
# `Tasks` (below) is `store.TaskStore` limited to the caller's organizations.
Engine = lifespans.EngineDependency

AuthContext = permissions.AuthContext


def requires(permission: str) -> typing.Any:
    """Return a route-level dependency enforcing `permission`.

    For routes that need the permission checked but never read the resulting
    context -- the read-only ones. Route-level rather than a parameter so
    there is no unused argument to discard, and the permission stays
    introspectable: the OpenAPI stamper walks the whole dependency tree.
    """
    return fastapi.Depends(permissions.require_permission(permission))


# An alias per permission whose routes actually use the context, to hand to
# `authorize`. Spelled out rather than built by a helper because a helper
# returning `Any` is invisible to the type checker, which would leave every
# route's `auth` parameter untyped.
RequiresCreate = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission(CREATE)),
]
RequiresWrite = typing.Annotated[
    permissions.AuthContext,
    fastapi.Depends(permissions.require_permission(WRITE)),
]


def is_admin(auth: AuthContext) -> bool:
    """Return whether `auth` may manage tasks it does not own."""
    return ADMIN in auth.permissions or auth.is_admin


def authorize_system_kind(auth: AuthContext, kind: str) -> None:
    """Raise 403 unless `auth` may act on a task of `kind`.

    A ``system`` task is off limits without ``scheduled_task:admin`` however
    it was created: those are the platform's own jobs, and the scheduler's
    service account is what creates them, so ownership alone would hand
    control of every system task to that account's holders. Creation checks
    this too -- against the requested kind rather than a stored one -- which
    is why it lives here and not inside :func:`authorize`.
    """
    if kind == 'system' and not is_admin(auth):
        raise fastapi.HTTPException(
            status_code=403,
            detail=f'{ADMIN} is required to manage system tasks',
        )


def authorize(auth: AuthContext, task: models.Task) -> None:
    """Raise 403 unless `auth` may manage `task`."""
    if is_admin(auth):
        return
    authorize_system_kind(auth, task.kind)
    if task.created_by != auth.principal_name:
        raise fastapi.HTTPException(
            status_code=403,
            detail=(
                f'{task.slug} belongs to {task.created_by}; '
                f'{ADMIN} is required to manage tasks owned by others'
            ),
        )


@dataclasses.dataclass(frozen=True)
class Scope:
    """The organizations whose tasks a caller can see and make, and the
    permissions of the caller in each one."""

    auth: AuthContext
    #: Slug to ID of each organization of the caller. Empty when
    #: :attr:`everything` is set.
    organizations: dict[str, str] = dataclasses.field(default_factory=dict)
    #: A platform admin or one of Imbi's own services, with a token
    #: that is not bound to one organization: the caller sees all
    #: tasks, also the tasks with no organization.
    everything: bool = False
    #: The permissions of the caller in each organization, by ID: those
    #: of their role there, limited to ``auth.permissions``.
    grants: dict[str, set[str]] = dataclasses.field(default_factory=dict)
    #: Finds an organization by its slug when :attr:`everything` is set,
    #: and the organization of a webhook (:meth:`webhook_error`).
    db: graph.Graph | None = None

    @property
    def readable(self) -> list[str]:
        """Return the IDs of the organizations where the caller has
        ``scheduled_task:read`` (see :meth:`has`)."""
        return [
            org_id
            for org_id in self.organizations.values()
            if self.has(READ, org_id)
        ]

    def allows(self, organization_id: str | None) -> bool:
        """Return whether the caller can see a task or run of
        `organization_id`."""
        return self.everything or (
            organization_id in self.organizations.values()
        )

    def require(
        self, permission: str, organization_id: str | None
    ) -> AuthContext:
        """Return the caller with only their permissions in
        `organization_id`.

        A permission of the caller in a different organization does not
        count, so it is not possible to manage the tasks of an
        organization with a role that the caller has in a different one.

        Raises:
            403: The caller does not have `permission` there.

        """
        if not self.has(permission, organization_id):
            raise fastapi.HTTPException(
                status_code=403,
                detail=f'{permission} is required in the organization',
            )
        if self.everything:
            return self.auth
        return self.auth.model_copy(
            update={
                'permissions': self.grants.get(organization_id or '', set())
            }
        )

    def has(self, permission: str, organization_id: str | None) -> bool:
        """Return whether the caller has `permission` in
        `organization_id` (see :meth:`require`).

        When :attr:`everything` is set, the permissions of the token
        count in each organization. The caller must still have
        `permission`: a move of a task needs ``scheduled_task:create``,
        which the ``scheduled_task:write`` of the route does not give.
        """
        if self.auth.is_admin:
            return True
        return permissions.holds(
            permission,
            self.auth.permissions
            if self.everything
            else self.grants.get(organization_id or '', set()),
        )

    async def resolve(self, slug: str | None) -> str | None:
        """Return the ID of the organization `slug` for a new or moved
        task.

        Raises:
            403: The caller is not a member of the organization.
            422: No organization, and the caller must give one; or no
                organization has the slug.

        """
        if slug is None:
            if self.everything:
                return None
            raise fastapi.HTTPException(
                status_code=422, detail='organization is required'
            )
        if not self.everything:
            if slug not in self.organizations:
                raise fastapi.HTTPException(
                    status_code=403,
                    detail=f'Not a member of organization {slug!r}',
                )
            return self.organizations[slug]
        assert self.db is not None  # noqa: S101 -- `scope` sets it
        records = await self.db.execute(_ORG_ID, {'slug': slug}, ['id'])
        if not records:
            raise fastapi.HTTPException(
                status_code=422, detail=f'No organization {slug!r}'
            )
        return str(graph.parse_agtype(records[0]['id']))

    async def webhook_error(
        self, organization_id: str | None, target: models.Target
    ) -> str | None:
        """Return why a task of `organization_id` cannot deliver to the
        webhook of `target`, or `None`.

        A task of an organization can deliver only to a webhook of the
        same organization. A task of no organization (only a caller that
        sees everything can make one) can deliver to all webhooks. The
        message is the same when the webhook is in a different
        organization and when it does not exist, so that it does not
        tell which webhooks other organizations have.
        """
        if organization_id is None or not isinstance(
            target, models.GatewayTarget
        ):
            return None
        assert self.db is not None  # noqa: S101 -- `scope` sets it
        records = await self.db.execute(
            _WEBHOOK_IN_ORG,
            {'webhook_id': target.webhook_id, 'org_id': organization_id},
            ['id'],
        )
        if records:
            return None
        return (
            f'No webhook {target.webhook_id!r} in the organization of the task'
        )


_ORG_ID: typing.LiteralString = (
    'MATCH (o:Organization {{slug: {slug}}}) WHERE o.id IS NOT NULL'
    ' RETURN o.id AS id'
)

# A WHERE clause, not a property map: AGE uses the unique index on
# ``Webhook.id`` only for the WHERE form.
_WEBHOOK_IN_ORG: typing.LiteralString = (
    'MATCH (w:Webhook)-[:BELONGS_TO]->(o:Organization)'
    ' WHERE w.id = {webhook_id} AND o.id = {org_id}'
    ' RETURN w.id AS id'
)


async def scope(
    db: graph.Pool,
    auth: typing.Annotated[
        AuthContext, fastapi.Depends(permissions.get_current_user)
    ],
) -> Scope:
    """Return the organizations of the caller.

    A platform admin, and the service accounts of imbi-scheduler and
    imbi-workflows, see all tasks. imbi-workflows keeps the tasks of the
    schedule triggers of all organizations. A token bound to one
    organization works only in it, also the token of a platform admin.
    """
    account = auth.service_account.slug if auth.service_account else None
    # A delegated request (`on_behalf_of`) takes the limits of the
    # accountable principal, so it never sees everything.
    if (
        auth.organization_slug is None
        and auth.on_behalf_of is None
        and (auth.is_admin or account in permissions.INTERNAL_ACCOUNTABLE)
    ):
        return Scope(auth, everything=True, db=db)
    organizations = await permissions.member_organizations(
        db, auth, org_slug=auth.organization_slug
    )
    return Scope(
        auth,
        organizations,
        db=db,
        grants={
            org_id: await _grants(db, auth, slug)
            for slug, org_id in organizations.items()
        },
    )


async def _grants(
    db: graph.Graph, auth: AuthContext, org_slug: str
) -> set[str]:
    """Return the permissions of the caller in the organization
    `org_slug`. For a scheduler request, only those that the principal
    accountable for the task has there too."""
    if auth.user is not None:
        granted = await permissions.load_principal_permissions(
            db, 'User', 'email', auth.user.email, org_slug=org_slug
        )
    else:
        assert auth.service_account is not None  # noqa: S101 -- a member
        granted = await permissions.load_principal_permissions(
            db,
            'ServiceAccount',
            'slug',
            auth.service_account.slug,
            org_slug=org_slug,
        )
    # `auth.permissions` has the limits of an API key or a client
    # credential, which the roles do not have.
    granted &= auth.permissions
    if auth.on_behalf_of is not None:
        granted &= await permissions.load_principal_permissions(
            db, *auth.on_behalf_of, org_slug=org_slug
        )
    return granted


Scoped = typing.Annotated[Scope, fastapi.Depends(scope)]


async def _scoped_tasks(tasks: store.TaskStore, scope: Scoped) -> store.Tasks:
    """Return the task store, limited to the organizations of the
    caller. A route cannot read a task of a different organization."""
    if scope.everything:
        return tasks
    return tasks.scoped(scope.organizations.values())


async def _readable_tasks(
    tasks: store.TaskStore, scope: Scoped
) -> store.Tasks:
    """Return the task store, limited to the organizations where the
    caller has ``scheduled_task:read``."""
    if scope.everything:
        return tasks
    return tasks.scoped(scope.readable)


#: For the routes that change a task. Each one checks its permission in
#: the organization of the task (:meth:`Scope.require`).
Tasks = typing.Annotated[store.Tasks, fastapi.Depends(_scoped_tasks)]
#: For the routes that only read.
ReadableTasks = typing.Annotated[store.Tasks, fastapi.Depends(_readable_tasks)]


#: The organization slug of a task, for the routes that take a task slug.
Organization = typing.Annotated[
    str | None,
    fastapi.Query(
        description='The organization of the task. Without a task of'
        ' this organization, the task of no organization with the slug.'
        ' An empty value selects only the task of no organization.'
        ' Required when the caller can see more than one task with the'
        ' slug.'
    ),
]


async def load(
    tasks: store.Tasks, slug: str, organization: str | None = None
) -> models.Task:
    """Return the task with `slug`, or raise 404.

    :class:`store.DuplicateSlug` (409) when `organization` is ``None``
    and more than one task has the slug.
    """
    task = await tasks.get(slug, organization)
    if task is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'No such scheduled task: {slug}'
        )
    return task


async def load_for_management(
    tasks: store.Tasks,
    slug: str,
    scope: Scope,
    permission: str,
    organization: str | None = None,
) -> models.Task:
    """Return the task with `slug`, enforcing the ownership rule and
    `permission` in the organization of the task.

    Existence is checked first, so a caller who cannot manage a task still
    learns it exists. That is the same disclosure every route here makes to
    anyone holding ``scheduled_task:read`` in the organization of the task
    -- which the ownership rule does not restrict, since reading the
    schedule is not managing it. A caller with neither `permission` nor
    ``scheduled_task:read`` there gets the 404 of a missing task.
    """
    task = await load(tasks, slug, organization)
    if not (
        scope.has(permission, task.organization_id)
        or scope.has(READ, task.organization_id)
    ):
        raise fastapi.HTTPException(
            status_code=404, detail=f'No such scheduled task: {slug}'
        )
    authorize(scope.require(permission, task.organization_id), task)
    return task
