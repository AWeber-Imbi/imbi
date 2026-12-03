"""Platform permissions: only a platform operator (``is_admin``) or a
role with ``platform = true`` has them."""

import asyncio
import datetime
import typing
import unittest
import uuid
from collections import abc
from unittest import mock

from fastapi import testclient

from apps.api.tests import support
from imbi.api import models
from imbi.api.auth import permissions, seed
from imbi.common import graph
from imbi.common.auth import permissions as common_permissions

_ADMIN_ROLE_GRANTS = set(seed.DEFAULT_ROLES[0][4])
_SCHEDULER_GRANTS = set(
    next(
        role[4]
        for role in seed.DEFAULT_ROLES
        if role[0] == common_permissions.SCHEDULER_ACCOUNT
    )
)
_SCHEDULER_MAINTENANCE = {
    perm for perm in _SCHEDULER_GRANTS if perm.startswith('admin:maintenance:')
}


class SeedTestCase(unittest.TestCase):
    def test_platform_permissions_are_seeded(self) -> None:
        names = {perm[0] for perm in seed.STANDARD_PERMISSIONS}
        self.assertLessEqual(common_permissions.PLATFORM_PERMISSIONS, names)


class LoadPrincipalPermissionsTestCase(unittest.IsolatedAsyncioTestCase):
    """Against the live graph."""

    async def asyncSetUp(self) -> None:
        await graph.initialize()
        self.db = graph.Graph()
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        sfx = uuid.uuid4().hex[:10]
        self.org = f'plt-org-{sfx}'
        self.role = f'plt-role-{sfx}'
        self.child = f'plt-child-{sfx}'
        self.heir = f'plt-heir-{sfx}@example.com'
        self.user = f'plt-user-{sfx}@example.com'
        self.org_admin = f'plt-admin-{sfx}@example.com'
        self.sa = f'plt-sa-{sfx}'
        # Copies of the seeded admin and scheduler roles. The seeded
        # slugs stay out of the shared test graph: other tests expect
        # that a 'developer' member has no permissions.
        self.admin_role = f'plt-adm-{sfx}'
        self.scheduler = f'plt-sch-{sfx}'
        self.addAsyncCleanup(self._cleanup)
        await self.db.execute(
            'UNWIND {names} AS name MERGE (:Permission {{name: name}})'
            ' RETURN 1 AS ok',
            {
                'names': sorted(
                    _ADMIN_ROLE_GRANTS
                    | _SCHEDULER_GRANTS
                    | {'user:update', 'project:read'}
                )
            },
            ['ok'],
        )
        for slug, platform, grants in (
            (self.admin_role, False, _ADMIN_ROLE_GRANTS),
            (self.scheduler, True, _SCHEDULER_GRANTS),
        ):
            await self.db.execute(
                'CREATE (r:Role {{slug: {slug}, name: {slug},'
                ' platform: {platform}}}) WITH r'
                ' MATCH (p:Permission) WHERE p.name IN {grants}'
                ' CREATE (r)-[:GRANTS]->(p) RETURN count(p) AS n',
                {'slug': slug, 'platform': platform, 'grants': sorted(grants)},
                ['n'],
            )
        await self.db.execute(
            """
            CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (:Role {{slug: {role}, name: {role}}})
            CREATE (:User {{email: {user}, is_active: true}})
                   -[:MEMBER_OF {{role: {role}}}]->(o)
            CREATE (:User {{email: {org_admin}, is_active: true}})
                   -[:MEMBER_OF {{role: {admin_role}}}]->(o)
            CREATE (:ServiceAccount {{slug: {sa}}})
                   -[:MEMBER_OF {{role: {scheduler}}}]->(o)
            CREATE (c:Role {{slug: {child}, name: {child}}})
            CREATE (:User {{email: {heir}, is_active: true}})
                   -[:MEMBER_OF {{role: {child}}}]->(o)
            RETURN 1 AS ok
            """,
            {
                'org': self.org,
                'role': self.role,
                'child': self.child,
                'heir': self.heir,
                'user': self.user,
                'org_admin': self.org_admin,
                'sa': self.sa,
                'scheduler': self.scheduler,
                'admin_role': self.admin_role,
            },
            ['ok'],
        )
        # A custom role that inherits from a platform role.
        await self.db.execute(
            'MATCH (c:Role {{slug: {child}}}) '
            'MATCH (s:Role {{slug: {scheduler}}}) '
            'CREATE (c)-[:INHERITS_FROM]->(s) RETURN 1 AS ok',
            {
                'child': self.child,
                'scheduler': self.scheduler,
            },
            ['ok'],
        )
        # An old custom role with a platform grant.
        await self.db.execute(
            'MATCH (r:Role {{slug: {role}}}) '
            "MATCH (p:Permission) WHERE p.name IN ['user:update', "
            "'admin:maintenance:org-purge', 'project:read'] "
            'MERGE (r)-[:GRANTS]->(p) RETURN count(p) AS n',
            {'role': self.role},
            ['n'],
        )

    async def _cleanup(self) -> None:
        await self.db.execute(
            'MATCH (n) WHERE n.slug IN [{org}, {role}, {child}, {sa},'
            ' {admin_role}, {scheduler}] '
            'OR n.email IN [{user}, {org_admin}, {heir}] DETACH DELETE n',
            {
                'org': self.org,
                'role': self.role,
                'child': self.child,
                'sa': self.sa,
                'user': self.user,
                'org_admin': self.org_admin,
                'heir': self.heir,
                'admin_role': self.admin_role,
                'scheduler': self.scheduler,
            },
        )

    async def _perms(self, label: str, prop: str, value: str) -> set[str]:
        return await common_permissions.load_principal_permissions(
            self.db,
            label,  # type: ignore[arg-type]
            prop,  # type: ignore[arg-type]
            value,
        )

    async def test_platform_grant_of_non_platform_role_is_ignored(
        self,
    ) -> None:
        perms = await self._perms('User', 'email', self.user)
        self.assertEqual(perms, {'project:read'})

    async def test_org_admin_has_no_platform_permission(self) -> None:
        perms = await self._perms('User', 'email', self.org_admin)
        self.assertIn('project:write', perms)
        self.assertFalse(
            {p for p in perms if common_permissions.is_platform_permission(p)}
        )

    async def test_scheduler_keeps_maintenance_permissions(self) -> None:
        perms = await self._perms('ServiceAccount', 'slug', self.sa)
        self.assertTrue(_SCHEDULER_MAINTENANCE)
        self.assertLessEqual(_SCHEDULER_MAINTENANCE, perms)

    async def test_role_permissions_ignore_platform_grant(self) -> None:
        # The check of a workflow activator (imbi-workflows).
        load = common_permissions.load_role_permissions
        self.assertEqual(await load(self.db, self.role), {'project:read'})
        self.assertLessEqual(
            _SCHEDULER_MAINTENANCE,
            await load(self.db, self.scheduler),
        )

    async def test_inherited_platform_grant_is_ignored(self) -> None:
        # Only the role of the membership decides, not an ancestor.
        by_role = await common_permissions.load_role_permissions(
            self.db, self.child
        )
        by_user = await self._perms('User', 'email', self.heir)
        for perms in (by_role, by_user):
            self.assertIn('scheduled_task:read', perms)
            self.assertFalse(
                {
                    p
                    for p in perms
                    if common_permissions.is_platform_permission(p)
                }
            )

    async def test_platform_role_ignores_non_platform_ancestor(
        self,
    ) -> None:
        # The granting role must also have platform = true: a platform
        # role does not get a platform permission from an ancestor
        # role without platform.
        prole = f'{self.role}-platform'

        async def cleanup() -> None:
            await self.db.execute(
                'MATCH (r:Role {{slug: {slug}}}) DETACH DELETE r',
                {'slug': prole},
            )

        self.addAsyncCleanup(cleanup)
        await self.db.execute(
            'MATCH (a:Role {{slug: {role}}}) '
            'CREATE (:Role {{slug: {slug}, name: {slug}, platform: true}})'
            '-[:INHERITS_FROM]->(a) RETURN 1 AS ok',
            {'role': self.role, 'slug': prole},
            ['ok'],
        )
        load = common_permissions.load_role_permissions
        self.assertEqual(await load(self.db, prole), {'project:read'})
        scheduler = await load(self.db, self.scheduler)
        self.assertEqual(len(_SCHEDULER_MAINTENANCE), 9)
        self.assertLessEqual(_SCHEDULER_MAINTENANCE, scheduler)

    async def test_setup_removes_platform_grants(self) -> None:
        await seed.revoke_platform_grants(self.db)
        records = await self.db.execute(
            'MATCH (r:Role)-[:GRANTS]->(p:Permission) '
            'WHERE r.slug IN [{role}, {scheduler}] '
            'RETURN r.slug AS role, p.name AS perm',
            {
                'role': self.role,
                'scheduler': self.scheduler,
            },
            ['role', 'perm'],
        )
        grants = {
            (graph.parse_agtype(r['role']), graph.parse_agtype(r['perm']))
            for r in records
        }
        self.assertIn((self.role, 'project:read'), grants)
        self.assertNotIn((self.role, 'user:update'), grants)
        self.assertNotIn((self.role, 'admin:maintenance:org-purge'), grants)
        self.assertIn(
            (
                self.scheduler,
                'admin:maintenance:org-purge',
            ),
            grants,
        )


class PlatformRoutesTestCase(support.SharedAppTestCase):
    """An organization admin gets 403 on platform routes; a platform
    operator passes the check."""

    ROUTES = (
        ('post', '/roles/', {'name': 'X', 'slug': 'x'}),
        ('patch', '/roles/developer', []),
        ('delete', '/roles/x', None),
        ('get', '/roles/developer/users', None),
        ('get', '/roles/developer/service-accounts', None),
        ('get', '/login-providers/', None),
        ('get', '/admin/local-auth', None),
        ('delete', '/users/someone@example.com', None),
        ('post', '/organizations/', {'name': 'X', 'slug': 'x'}),
        ('delete', '/organizations/x', None),
        ('post', '/service-accounts/', {}),
        ('get', '/maintenance/operations', None),
        ('delete', '/blueprints/Project/x', None),
    )

    def setUp(self) -> None:
        self.auth = permissions.AuthContext(
            user=models.User(
                email='org-admin@example.com',
                display_name='Org Admin',
                is_active=True,
                is_admin=False,
                created_at=datetime.datetime.now(datetime.UTC),
            ),
            session_id='s',
            auth_method='jwt',
            permissions=set(_ADMIN_ROLE_GRANTS),
        )

        async def current_user() -> permissions.AuthContext:
            return self.auth

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            current_user
        )
        self.mock_db = support.lock_on_match(mock.AsyncMock(spec=graph.Graph))
        self.mock_db.match.return_value = []
        self.mock_db.execute.return_value = []
        self.test_app.dependency_overrides[graph._inject_graph] = (
            lambda: self.mock_db
        )
        self.client = testclient.TestClient(
            self.test_app, raise_server_exceptions=False
        )

    def _call(self, method: str, path: str, body: object) -> int:
        kwargs = {} if body is None else {'json': body}
        return self.client.request(method, path, **kwargs).status_code

    def test_org_admin_gets_403(self) -> None:
        for method, path, body in self.ROUTES:
            with self.subTest(method=method, path=path):
                self.assertEqual(self._call(method, path, body), 403)

    def test_platform_operator_passes(self) -> None:
        assert self.auth.user is not None
        self.auth.user.is_admin = True
        self.auth.permissions = set()
        for method, path, body in self.ROUTES:
            with self.subTest(method=method, path=path):
                self.assertNotEqual(self._call(method, path, body), 403)

    def test_grant_platform_permission(self) -> None:
        self.auth.user.is_admin = True  # type: ignore[union-attr]
        perm = models.Permission(
            name='user:update', resource_type='user', action='update'
        )
        for platform, status in ((False, 422), (True, 204)):
            with self.subTest(platform=platform):
                self.mock_db.match.side_effect = [
                    [models.Role(slug='r', name='R', platform=platform)],
                    [perm],
                ]
                response = self.client.post(
                    '/roles/r/permissions',
                    json={'permission_name': 'user:update'},
                )
                self.assertEqual(response.status_code, status)

    def test_grant_platform_permission_needs_operator(self) -> None:
        # A holder of role:update cannot widen a platform role.
        self.auth.permissions = {'role:update'}
        self.mock_db.match.side_effect = [
            [models.Role(slug='r', name='R', platform=True)],
            [
                models.Permission(
                    name='user:update', resource_type='user', action='update'
                )
            ],
        ]
        response = self.client.post(
            '/roles/r/permissions', json={'permission_name': 'user:update'}
        )
        self.assertEqual(response.status_code, 403)

    def test_demote_role_with_platform_edges(self) -> None:
        self.auth.user.is_admin = True  # type: ignore[union-attr]
        self.mock_db.match.return_value = [
            models.Role(slug='r', name='R', platform=True)
        ]
        cases = (
            ({'perms': '["user:update"]', 'parents': '[]'}, 422),
            ({'perms': '[]', 'parents': '["imbi-scheduler"]'}, 422),
            ({'perms': '["project:read"]', 'parents': '[]'}, 200),
        )
        for record, status in cases:
            with self.subTest(record=record):
                counts = {'user_count': '0', 'permission_count': '1'}
                self.mock_db.execute.side_effect = [[record], [], [counts]]
                response = self.client.patch(
                    '/roles/r',
                    json=[
                        {'op': 'replace', 'path': '/platform', 'value': False}
                    ],
                )
                self.assertEqual(response.status_code, status)

    def test_create_role_with_platform_edges(self) -> None:
        # A role without platform cannot get a platform permission or a
        # platform parent role from the body either.
        self.auth.user.is_admin = True  # type: ignore[union-attr]
        self.mock_db.match.return_value = [
            models.Role(slug='imbi-scheduler', name='S', platform=True)
        ]
        bodies = (
            {
                'permissions': [
                    {
                        'name': 'user:update',
                        'resource_type': 'user',
                        'action': 'update',
                    }
                ]
            },
            {'parent_role': {'slug': 'imbi-scheduler', 'name': 'S'}},
        )
        for body in bodies:
            with self.subTest(body=body):
                response = self.client.post(
                    '/roles/', json={'name': 'X', 'slug': 'x', **body}
                )
                self.assertEqual(response.status_code, 422)

    def test_only_platform_operator_sets_platform(self) -> None:
        # A service account with ``role:create``, for example, cannot
        # make a platform role.
        self.auth.permissions = {'role:create'}
        response = self.client.post(
            '/roles/', json={'name': 'X', 'slug': 'x', 'platform': True}
        )
        self.assertEqual(response.status_code, 403)


class PatchRoleRenameTestCase(unittest.IsolatedAsyncioTestCase):
    """PATCH renames the role at the URL slug, and the role writes wait
    for the lock of each role they check; against the live graph."""

    async def asyncSetUp(self) -> None:
        await graph.initialize()
        self.db = graph.Graph()
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        sfx = uuid.uuid4().hex[:10]
        self.role = f'ren-role-{sfx}'
        self.other = f'ren-other-{sfx}'
        self.new = f'ren-new-{sfx}'
        self.addAsyncCleanup(self._cleanup)
        await self.db.execute(
            'CREATE (:Role {{slug: {role}, name: {role}, platform: false}})'
            ' CREATE (:Role {{slug: {other}, name: {other},'
            ' platform: true}}) RETURN 1 AS ok',
            {'role': self.role, 'other': self.other},
            ['ok'],
        )
        self.auth = permissions.AuthContext(
            user=None, session_id='s', auth_method='jwt'
        )
        self.request = mock.Mock()
        self.request.app.url_path_for.return_value = '/roles/x'

    async def _cleanup(self) -> None:
        await self.db.execute(
            'MATCH (n:Role) WHERE n.slug IN [{a}, {b}, {c}] DETACH DELETE n',
            {'a': self.role, 'b': self.other, 'c': self.new},
        )

    async def _patch(
        self, slug: str, path: str, value: object
    ) -> dict[str, object]:
        from imbi.api.endpoints import roles
        from imbi.common import patch as json_patch

        return await roles.patch_role(
            slug,
            [json_patch.PatchOperation(op='replace', path=path, value=value)],
            self.request,
            self.db,  # type: ignore[arg-type]
            self.auth,
        )

    async def _rename(self, new_slug: str) -> dict[str, object]:
        return await self._patch(self.role, '/slug', new_slug)

    async def test_rename_onto_existing_role_conflicts(self) -> None:
        import fastapi

        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._rename(self.other)
        self.assertEqual(ctx.exception.status_code, 409)
        other = await self.db.match(models.Role, {'slug': self.other})
        self.assertEqual(len(other), 1)
        self.assertEqual(other[0].name, self.other)
        self.assertTrue(other[0].platform)
        self.assertEqual(
            len(await self.db.match(models.Role, {'slug': self.role})), 1
        )

    async def test_rename(self) -> None:
        result = await self._rename(self.new)
        self.assertEqual(result['slug'], self.new)
        self.assertEqual(
            await self.db.match(models.Role, {'slug': self.role}), []
        )
        renamed = await self.db.match(models.Role, {'slug': self.new})
        self.assertEqual(len(renamed), 1)
        self.assertEqual(renamed[0].name, self.role)

    async def test_rename_platform_role_is_refused(self) -> None:
        import fastapi

        with self.assertRaises(fastapi.HTTPException) as ctx:
            await self._patch(self.other, '/slug', self.new)
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(
            len(await self.db.match(models.Role, {'slug': self.other})), 1
        )
        self.assertEqual(
            await self.db.match(models.Role, {'slug': self.new}), []
        )

    async def test_rename_keeps_member_permissions(self) -> None:
        sfx = uuid.uuid4().hex[:10]
        org, user, sa = (
            f'ren-org-{sfx}',
            f'ren-user-{sfx}@example.com',
            f'ren-sa-{sfx}',
        )
        self.addAsyncCleanup(
            self.db.execute,
            'MATCH (n) WHERE n.slug IN [{org}, {sa}] OR n.email = {user}'
            ' DETACH DELETE n',
            {'org': org, 'sa': sa, 'user': user},
        )
        await self.db.execute(
            "MERGE (:Permission {{name: 'project:read'}}) RETURN 1 AS ok",
            None,
            ['ok'],
        )
        await self.db.execute(
            'MATCH (r:Role {{slug: {role}}})'
            " MATCH (p:Permission {{name: 'project:read'}})"
            ' CREATE (r)-[:GRANTS]->(p)'
            ' CREATE (o:Organization {{id: {org}, slug: {org}, name: {org}}})'
            ' CREATE (:User {{email: {user}, is_active: true}})'
            '        -[:MEMBER_OF {{role: {role}}}]->(o)'
            ' CREATE (:ServiceAccount {{slug: {sa}}})'
            '        -[:MEMBER_OF {{role: {role}}}]->(o)'
            ' RETURN 1 AS ok',
            {'role': self.role, 'org': org, 'user': user, 'sa': sa},
            ['ok'],
        )
        await self._rename(self.new)
        load = common_permissions.load_principal_permissions
        self.assertEqual(
            await load(self.db, 'User', 'email', user), {'project:read'}
        )
        self.assertEqual(
            await load(self.db, 'ServiceAccount', 'slug', sa),
            {'project:read'},
        )
        # No edge keeps the old slug, so a new role with that slug
        # gets no memberships.
        stale = await self.db.execute(
            'MATCH ()-[m:MEMBER_OF]->() WHERE m.role = {role}'
            ' RETURN count(m) AS n',
            {'role': self.role},
            ['n'],
        )
        self.assertEqual(graph.parse_agtype(stale[0]['n']), 0)

    async def test_patch_waits_for_the_role_lock(self) -> None:
        # The lock serializes the writes of one role: a PATCH waits
        # while another holder (here the test) has the lock.
        from imbi.api.endpoints import roles

        held, release = asyncio.Event(), asyncio.Event()

        async def hold(_execute: graph.CypherExecute) -> None:
            held.set()
            await release.wait()

        holder = asyncio.create_task(
            self.db.locked(roles._role_lock(self.role), hold)
        )
        await held.wait()
        patch = asyncio.create_task(
            self._patch(self.role, '/description', 'changed')
        )
        try:
            await asyncio.sleep(0.5)
            self.assertFalse(patch.done())
        finally:
            # Release the holder and finish both tasks also when the
            # assertion fails.
            release.set()
            await asyncio.wait([holder, patch])
        holder.result()
        patch.result()
        role = (await self.db.match(models.Role, {'slug': self.role}))[0]
        self.assertEqual(role.description, 'changed')

    async def test_demote(self) -> None:
        with mock.patch.object(permissions, 'require_platform_operator'):
            await self._patch(self.other, '/platform', False)
        role = (await self.db.match(models.Role, {'slug': self.other}))[0]
        self.assertFalse(role.platform)

    async def test_concurrent_demotion_and_platform_grant(self) -> None:
        # Both requests check the platform state of the role. Run
        # together, one of them is refused, so the role never ends up
        # without platform and with a platform grant.
        import fastapi

        from imbi.api.endpoints import roles

        perm = f'admin:maintenance:ren-{uuid.uuid4().hex[:10]}'
        self.addAsyncCleanup(
            self.db.execute,
            'MATCH (p:Permission {{name: {perm}}}) DETACH DELETE p',
            {'perm': perm},
        )
        await self.db.execute(
            'CREATE (:Permission {{name: {perm}}}) RETURN 1 AS ok',
            {'perm': perm},
            ['ok'],
        )
        with mock.patch.object(permissions, 'require_platform_operator'):
            results = await asyncio.gather(
                self._patch(self.other, '/platform', False),
                roles.grant_permission(
                    self.other,
                    self.db,  # type: ignore[arg-type]
                    self.auth,
                    permission_name=perm,
                ),
                return_exceptions=True,
            )
        refused = [
            r
            for r in results
            if isinstance(r, fastapi.HTTPException) and r.status_code == 422
        ]
        self.assertEqual(len(refused), 1, results)
        role = (await self.db.match(models.Role, {'slug': self.other}))[0]
        grants = await self.db.execute(
            'MATCH (:Role {{slug: {slug}}})-[g:GRANTS]->'
            '(:Permission {{name: {perm}}}) RETURN count(g) AS n',
            {'slug': self.other, 'perm': perm},
            ['n'],
        )
        granted = graph.parse_agtype(grants[0]['n']) == 1
        self.assertEqual(role.platform, granted)

    async def _blocked_by_role(
        self,
        slug: str,
        call: abc.Callable[[], abc.Awaitable[object]],
        change: str,
    ) -> object:
        """Hold the lock of role *slug*, start *call*, and once it waits
        for the lock run the Cypher *change* in the transaction that
        holds it. Return the result or the exception of *call*."""
        from imbi.api.endpoints import roles

        ready = asyncio.Event()
        release = asyncio.Event()
        held: dict[str, typing.Any] = {}

        async def hold(execute: graph.CypherExecute, conn: typing.Any) -> None:
            held.update(execute=execute, conn=conn)
            ready.set()
            await release.wait()

        holder = asyncio.create_task(
            self.db.locked_with_connection(roles._role_lock(slug), hold)
        )
        request: asyncio.Task[object] | None = None
        try:
            async with asyncio.timeout(10):
                await ready.wait()
            request = asyncio.ensure_future(call())
            await support.until_blocked_by(self.db.pool, held['conn'])
            await held['execute'](change, {'slug': slug}, ['ok'])
        finally:
            release.set()
            await holder
            outcome = (
                None
                if request is None
                else (await asyncio.gather(request, return_exceptions=True))[0]
            )
        return outcome

    async def test_patch_parent_waits_for_the_parent_lock(self) -> None:
        import fastapi

        from imbi.api.endpoints import roles
        from imbi.common import patch as json_patch

        await self.db.execute(
            'CREATE (:Role {{slug: {slug}, name: {slug}, platform: false}})'
            ' RETURN 1 AS ok',
            {'slug': self.new},
            ['ok'],
        )
        # The parent becomes a platform role while the PATCH waits, so
        # the check must see it.
        outcome = await self._blocked_by_role(
            self.new,
            lambda: roles.patch_role(
                self.role,
                [
                    json_patch.PatchOperation(
                        op='add',
                        path='/parent_role',
                        value={'slug': self.new, 'name': self.new},
                    )
                ],
                self.request,
                self.db,  # type: ignore[arg-type]
                self.auth,
            ),
            'MATCH (r:Role {{slug: {slug}}}) SET r.platform = true'
            ' RETURN 1 AS ok',
        )
        assert isinstance(outcome, fastapi.HTTPException), outcome
        self.assertEqual(outcome.status_code, 422)
        edges = await self.db.execute(
            'MATCH (:Role {{slug: {slug}}})-[e:INHERITS_FROM]->()'
            ' RETURN count(e) AS n',
            {'slug': self.role},
            ['n'],
        )
        self.assertEqual(graph.parse_agtype(edges[0]['n']), 0)

    async def test_delete_waits_for_the_role_lock(self) -> None:
        from imbi.api.endpoints import roles

        # A write of the role that holds the lock finishes first.
        outcome = await self._blocked_by_role(
            self.role,
            lambda: roles.delete_role(
                self.role,
                self.db,  # type: ignore[arg-type]
                self.auth,
            ),
            'MATCH (r:Role {{slug: {slug}}}) SET r.description = {slug}'
            ' RETURN 1 AS ok',
        )
        self.assertIsNone(outcome)
        self.assertEqual(
            await self.db.match(models.Role, {'slug': self.role}), []
        )
