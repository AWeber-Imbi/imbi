"""Tests for authentication system seeding."""

import unittest
import uuid
from unittest import mock

from imbi.api.auth import seed
from imbi.common import graph
from imbi.common.auth import permissions as common_permissions


class SeedPermissionsTestCase(unittest.IsolatedAsyncioTestCase):
    """Test permission seeding functionality."""

    async def test_seed_permissions_creates_all(self) -> None:
        """Verify all standard permissions are created."""
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [
            {'created': len(seed.STANDARD_PERMISSIONS)}
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            count = await seed.seed_permissions(mock_db)

        self.assertEqual(count, len(seed.STANDARD_PERMISSIONS))
        mock_db.execute.assert_awaited_once()

    async def test_seed_permissions_idempotent(self) -> None:
        """Second run creates no duplicates."""
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [{'created': 0}]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            count = await seed.seed_permissions(mock_db)

        self.assertEqual(count, 0)
        mock_db.execute.assert_awaited_once()

    async def test_cleanup_retired_permissions_removes(self) -> None:
        """Retired permissions are detach-deleted when present."""
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [{'removed': 4}]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            removed = await seed.cleanup_retired_permissions(mock_db)

        self.assertEqual(removed, 4)
        # One query to count, one for each renamed permission to move
        # its grants, one to detach-delete.
        self.assertEqual(
            mock_db.execute.await_count, len(seed.RENAMED_PERMISSIONS) + 2
        )
        grant = mock_db.execute.await_args_list[1]
        self.assertIn('MERGE (r)-[:GRANTS]->(p)', grant.args[0])
        self.assertEqual(
            grant.args[1], {'old': 'agent_task:read', 'new': 'ticket:read'}
        )

    async def test_cleanup_retired_permissions_noop(self) -> None:
        """No delete is issued when nothing retired remains."""
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [{'removed': 0}]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            removed = await seed.cleanup_retired_permissions(mock_db)

        self.assertEqual(removed, 0)
        mock_db.execute.assert_awaited_once()

    async def test_permission_format_validation(self) -> None:
        """Ensure all permission names match resource_type:action."""
        for (
            name,
            resource_type,
            action,
            _description,
        ) in seed.STANDARD_PERMISSIONS:
            expected_name = f'{resource_type}:{action}'
            self.assertEqual(
                name,
                expected_name,
                f'Permission {name!r} should be {expected_name!r}',
            )


class SeedDefaultRolesTestCase(unittest.IsolatedAsyncioTestCase):
    """Test default role seeding functionality."""

    async def test_seed_default_roles_creates_all(self) -> None:
        """Verify every default role is created."""
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [{'created': len(seed.DEFAULT_ROLES)}]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            count = await seed.seed_default_roles(mock_db)

        self.assertEqual(count, len(seed.DEFAULT_ROLES))
        # One statement for the roles, a second for their GRANTS edges.
        self.assertEqual(mock_db.execute.await_count, 2)

    async def test_seed_default_roles_idempotent(self) -> None:
        """Second run creates no duplicate roles."""
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [{'created': 0}]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            count = await seed.seed_default_roles(mock_db)

        self.assertEqual(count, 0)
        self.assertEqual(mock_db.execute.await_count, 2)

    async def test_grants_are_a_separate_unlimited_statement(self) -> None:
        """Every GRANTS row must be consumed, not just the first.

        Regression: the grants used to be a trailing ``UNWIND`` on the
        role query ending in ``RETURN created LIMIT 1``. AGE stopped
        pulling rows at the limit, so exactly one GRANTS edge was ever
        written and every seeded role came up granting nothing. The
        grant statement must stand alone and end in an aggregate, which
        forces the whole UNWIND to be evaluated.
        """
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [{'created': 0, 'granted': 0}]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            await seed.seed_default_roles(mock_db)

        role_query = mock_db.execute.await_args_list[0].args[0]
        grant_query = mock_db.execute.await_args_list[1].args[0]
        self.assertNotIn('GRANTS', role_query)
        self.assertNotIn('LIMIT', grant_query)
        self.assertIn('MERGE (gr)-[:GRANTS]->(gp)', grant_query)
        self.assertIn('count(gp) AS granted', grant_query)
        # One grant row per (role, permission) pair in the table.
        expected = sum(len(role[4]) for role in seed.DEFAULT_ROLES)
        self.assertEqual(grant_query.count('perm:'), expected)

    def test_default_roles_structure(self) -> None:
        """Verify default role definitions are well-formed."""
        role_slugs = {role[0] for role in seed.DEFAULT_ROLES}
        self.assertEqual(
            role_slugs,
            {
                'admin',
                'developer',
                'default',
                'readonly',
                'imbi-scheduler',
                'imbi-gateway',
                'imbi-workflows',
                'imbi-assistant',
                'imbi-slackbot',
                'imbi-pm',
            },
        )

        # Verify admin has all permissions but the platform permissions
        admin_role = next(r for r in seed.DEFAULT_ROLES if r[0] == 'admin')
        admin_permissions = admin_role[4]
        self.assertEqual(
            set(admin_permissions),
            {
                p[0]
                for p in seed.STANDARD_PERMISSIONS
                if not common_permissions.is_platform_permission(p[0])
            },
        )

    def test_pool_writes_are_not_a_permission(self) -> None:
        """Only ``is_admin`` changes runner pools; no role can grant it."""
        names = {p[0] for p in seed.STANDARD_PERMISSIONS}
        self.assertIn('harness_pool:read', names)
        self.assertNotIn('harness_pool:write', names)

    def test_exactly_one_role_is_default(self) -> None:
        """Exactly one seeded role is the auto-assignment target."""
        defaults = [r for r in seed.DEFAULT_ROLES if r[5]]
        self.assertEqual(
            len(defaults),
            1,
            'Exactly one DEFAULT_ROLES entry must set is_default=True',
        )
        self.assertEqual(defaults[0][0], 'default')

        # Verify developer has subset of permissions
        dev_role = next(r for r in seed.DEFAULT_ROLES if r[0] == 'developer')
        dev_permissions = dev_role[4]
        self.assertGreater(len(dev_permissions), 0)
        self.assertLess(
            len(dev_permissions),
            len(seed.STANDARD_PERMISSIONS),
        )
        self.assertIn('blueprint:read', dev_permissions)
        self.assertNotIn('blueprint:write', dev_permissions)

        # Verify readonly has only read permissions plus self-service
        # identity management (so readonly users can connect/disconnect
        # their own identity providers).
        readonly_role = next(
            r for r in seed.DEFAULT_ROLES if r[0] == 'readonly'
        )
        readonly_permissions = readonly_role[4]
        self_service = {'me:identities:manage'}
        self.assertTrue(
            all(
                ':read' in perm or perm in self_service
                for perm in readonly_permissions
            ),
            'Readonly role should only have read or self-service permissions',
        )

    def test_agent_permission_grants(self) -> None:
        """Agent permissions go to the roles the Agents UI needs."""
        perm_names = {p[0] for p in seed.STANDARD_PERMISSIONS}
        for action in ('create', 'read', 'write', 'delete'):
            self.assertIn(f'agent:{action}', perm_names)
        roles = {r[0]: set(r[4]) for r in seed.DEFAULT_ROLES}
        self.assertLessEqual(
            {'agent:create', 'agent:read', 'agent:write'}, roles['developer']
        )
        self.assertNotIn('agent:delete', roles['developer'])
        for slug in ('default', 'readonly', 'imbi-scheduler'):
            with self.subTest(role=slug):
                self.assertIn('agent:read', roles[slug])
                self.assertFalse(
                    {'agent:create', 'agent:write', 'agent:delete'}
                    & roles[slug]
                )

    def test_ticket_permission_grants(self) -> None:
        """A new user can work with tickets, but not delete them."""
        roles = {r[0]: set(r[4]) for r in seed.DEFAULT_ROLES}
        work = {'ticket:create', 'ticket:manage', 'ticket:resolve'}
        for slug in ('default', 'developer'):
            with self.subTest(role=slug):
                self.assertLessEqual(work | {'ticket:read'}, roles[slug])
                self.assertNotIn('ticket:delete', roles[slug])
                # A failed check can roll back a deploy (D9).
                self.assertNotIn('ticket:check', roles[slug])

    def test_developer_can_grant_agent_secrets(self) -> None:
        """The agent Access tab needs these grants to show and add grants."""
        roles = {r[0]: set(r[4]) for r in seed.DEFAULT_ROLES}
        self.assertLessEqual(
            {
                'secret_binding:read',
                'secret_grant:read',
                'secret_grant:write',
                'secret_provider:read',
            },
            roles['developer'],
        )

    def test_project_delivery_permission_grants(self) -> None:
        """Developers deploy and sync; every reader sees delivery state.

        Without these grants a developer gets 403 from the Deployments
        tab, the Operations Log, deploy/promote, and the Doctor tab's
        Sync PRs and Sync Commits & Tags buttons.
        """
        reads = {
            'project:commits:read',
            'project:deployment:read',
            'project:pull-requests:read',
        }
        roles = {r[0]: set(r[4]) for r in seed.DEFAULT_ROLES}
        self.assertLessEqual(
            reads
            | {
                'project:commits:write',
                'project:deployment:write',
                'project:pull-requests:write',
                'operations_log:read',
            },
            roles['developer'],
        )
        for slug in ('default', 'readonly'):
            with self.subTest(role=slug):
                self.assertLessEqual(reads, roles[slug])

    def test_read_only_roles_can_read_the_schedule(self) -> None:
        """Every read-only role grants ``scheduled_task:read``.

        imbi-scheduler leaves its list and history routes open to anyone
        holding it -- reading the schedule is not managing it, and an operator
        asking why something fired needs to see the task that did it. A role
        granting every other ``:read`` and not this one would hide the
        scheduler from exactly those users.
        """
        for slug in ('default', 'readonly'):
            with self.subTest(role=slug):
                role = next(r for r in seed.DEFAULT_ROLES if r[0] == slug)
                self.assertIn('scheduled_task:read', role[4])

    def test_internal_service_roles_grant_seeded_permissions(self) -> None:
        """The service roles reference permissions that actually exist.

        ``seed_default_roles`` MATCHes each permission by name, so a typo
        here costs the service that grant silently rather than failing.
        """
        perm_names = {p[0] for p in seed.STANDARD_PERMISSIONS}
        for slug in ('imbi-scheduler', 'imbi-gateway', 'imbi-workflows'):
            with self.subTest(role=slug):
                role = next(r for r in seed.DEFAULT_ROLES if r[0] == slug)
                self.assertLessEqual(set(role[4]), perm_names)

    def test_internal_service_roles_are_least_privilege(self) -> None:
        """Neither service role can write outside what it calls.

        The scheduler manages the schedule and reads everything else; the
        gateway writes only projects (which covers releases and SBOMs).
        Both can start agent tasks (ADR 0020) and workflow runs (ADR
        0021), with their own origin. The scheduler can also start the
        marketplace-sync, cve-sync, ai-model-calls-prune,
        plugin-step-calls-prune, org-purge, orphan-purge,
        deployment-sweep, drift-classify, and deployment-state-backfill
        maintenance operations, which its system tasks call. Widening
        either is a deliberate decision, not a drive-by edit.
        """
        scheduler = next(
            r for r in seed.DEFAULT_ROLES if r[0] == 'imbi-scheduler'
        )
        non_read = {
            perm
            for perm in scheduler[4]
            if ':read' not in perm and not perm.startswith('scheduled_task:')
        }
        self.assertEqual(
            non_read,
            {
                'ticket:create',
                'workflow:run',
                'admin:maintenance:marketplace-sync',
                'admin:maintenance:cve-sync',
                'admin:maintenance:ai-model-calls-prune',
                'admin:maintenance:plugin-step-calls-prune',
                'admin:maintenance:org-purge',
                'admin:maintenance:orphan-purge',
                'admin:maintenance:deployment-sweep',
                'admin:maintenance:drift-classify',
                'admin:maintenance:deployment-state-backfill',
            },
        )

        gateway = next(r for r in seed.DEFAULT_ROLES if r[0] == 'imbi-gateway')
        self.assertEqual(
            {perm for perm in gateway[4] if ':read' not in perm},
            {
                'project:write',
                'ticket:create',
                'workflow:run',
            },
        )

    def test_internal_service_roles_are_not_auto_assigned(self) -> None:
        """A person logging in never lands in a service role."""
        for slug in ('imbi-scheduler', 'imbi-gateway'):
            with self.subTest(role=slug):
                role = next(r for r in seed.DEFAULT_ROLES if r[0] == slug)
                self.assertFalse(role[5])

    def test_no_group_permissions(self) -> None:
        """Verify no group permissions exist."""
        perm_names = {p[0] for p in seed.STANDARD_PERMISSIONS}
        group_perms = {p for p in perm_names if p.startswith('group:')}
        self.assertEqual(
            group_perms, set(), 'No group permissions should exist'
        )


class SeedDefaultOrganizationTestCase(
    unittest.IsolatedAsyncioTestCase,
):
    """Test default organization seeding."""

    async def test_seed_default_organization_creates(self) -> None:
        """Verify default organization is created when new."""
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [{'is_new': True}]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            created = await seed.seed_default_organization(mock_db)

        self.assertTrue(created)
        query, params = mock_db.execute.call_args_list[1].args
        self.assertIn('SET o.id = coalesce(o.id, {id})', query)
        self.assertTrue(params['id'])

    async def test_seed_default_organization_idempotent(
        self,
    ) -> None:
        """Second run does not recreate the organization."""
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [{'is_new': False}]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            created = await seed.seed_default_organization(mock_db)

        self.assertFalse(created)


class BootstrapAuthSystemTestCase(unittest.IsolatedAsyncioTestCase):
    """Test complete bootstrap orchestration."""

    async def test_bootstrap_auth_system_complete(self) -> None:
        """Complete bootstrap creates all seed entities."""
        mock_db = mock.AsyncMock()

        with (
            mock.patch(
                'imbi.api.auth.seed.seed_default_organization',
                return_value=True,
            ) as mock_org,
            mock.patch(
                'imbi.api.auth.seed.cleanup_retired_permissions',
                return_value=0,
            ),
            mock.patch(
                'imbi.api.auth.seed.seed_permissions',
                return_value=len(seed.STANDARD_PERMISSIONS),
            ) as mock_perms,
            mock.patch(
                'imbi.api.auth.seed.seed_default_roles',
                return_value=len(seed.DEFAULT_ROLES),
            ) as mock_roles,
        ):
            result = await seed.bootstrap_auth_system(mock_db)

        mock_org.assert_called_once_with(mock_db, 'default', 'Default')
        mock_perms.assert_called_once_with(mock_db)
        mock_roles.assert_called_once_with(mock_db)

        self.assertTrue(result['organization'])
        self.assertEqual(
            result['permissions'],
            len(seed.STANDARD_PERMISSIONS),
        )
        self.assertEqual(result['roles'], len(seed.DEFAULT_ROLES))

    async def test_bootstrap_auth_system_idempotent(self) -> None:
        """Bootstrap can be safely run multiple times."""
        mock_db = mock.AsyncMock()

        with (
            mock.patch(
                'imbi.api.auth.seed.seed_default_organization',
                return_value=False,
            ),
            mock.patch(
                'imbi.api.auth.seed.cleanup_retired_permissions',
                return_value=0,
            ),
            mock.patch(
                'imbi.api.auth.seed.seed_permissions',
                return_value=0,
            ),
            mock.patch(
                'imbi.api.auth.seed.seed_default_roles',
                return_value=0,
            ),
        ):
            result = await seed.bootstrap_auth_system(mock_db)

        self.assertFalse(result['organization'])
        self.assertEqual(result['permissions'], 0)
        self.assertEqual(result['roles'], 0)

    async def test_bootstrap_result_has_no_group_key(self) -> None:
        """Verify bootstrap result does not contain group key."""
        mock_db = mock.AsyncMock()

        with (
            mock.patch(
                'imbi.api.auth.seed.seed_default_organization',
                return_value=True,
            ),
            mock.patch(
                'imbi.api.auth.seed.cleanup_retired_permissions',
                return_value=0,
            ),
            mock.patch(
                'imbi.api.auth.seed.seed_permissions',
                return_value=0,
            ),
            mock.patch(
                'imbi.api.auth.seed.seed_default_roles',
                return_value=0,
            ),
        ):
            result = await seed.bootstrap_auth_system(mock_db)

        self.assertNotIn('group', result)


class CheckIfSeededTestCase(unittest.IsolatedAsyncioTestCase):
    """Test seeding status check."""

    async def test_check_if_seeded_true(self) -> None:
        """Returns True when all seed components exist."""
        expected_perms = len(seed.STANDARD_PERMISSIONS)
        expected_roles = len(seed.DEFAULT_ROLES)
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [
            {
                'perm_count': expected_perms,
                'role_count': expected_roles,
                'org_count': 1,
            }
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            is_seeded = await seed.check_if_seeded(mock_db)

        self.assertTrue(is_seeded)

    async def test_check_if_seeded_false_no_permissions(
        self,
    ) -> None:
        """Returns False when no permissions exist."""
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [
            {
                'perm_count': 0,
                'role_count': 0,
                'org_count': 0,
            }
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            is_seeded = await seed.check_if_seeded(mock_db)

        self.assertFalse(is_seeded)

    async def test_check_if_seeded_false_partial_seed(
        self,
    ) -> None:
        """Returns False when only permissions seeded."""
        expected_perms = len(seed.STANDARD_PERMISSIONS)
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = [
            {
                'perm_count': expected_perms,
                'role_count': 0,
                'org_count': 0,
            }
        ]

        with mock.patch(
            'imbi.common.graph.parse_agtype',
            side_effect=lambda x: x,
        ):
            is_seeded = await seed.check_if_seeded(mock_db)

        self.assertFalse(is_seeded)

    async def test_check_if_seeded_false_empty_result(
        self,
    ) -> None:
        """Returns False when query returns empty."""
        mock_db = mock.AsyncMock()
        mock_db.execute.return_value = []

        is_seeded = await seed.check_if_seeded(mock_db)

        self.assertFalse(is_seeded)


class StandardPermissionsTests(unittest.TestCase):
    """Tests for the STANDARD_PERMISSIONS catalogue."""

    def test_operations_log_permissions_present(self) -> None:
        slugs = {perm[0] for perm in seed.STANDARD_PERMISSIONS}
        for action in ('create', 'read', 'update', 'delete'):
            with self.subTest(action=action):
                self.assertIn(f'operations_log:{action}', slugs)


class RenamedPermissionsTestCase(unittest.IsolatedAsyncioTestCase):
    """ADR 0028, release B, on the graph: a custom role keeps its access
    when the ``agent_task`` permissions go."""

    async def asyncSetUp(self) -> None:
        self.role = f'custom-{uuid.uuid4().hex[:10]}'
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            'MERGE (old:Permission {{name: {old}}}) '
            'MERGE (new:Permission {{name: {new}}}) '
            'CREATE (r:Role {{slug: {role}}})-[:GRANTS]->(old) '
            'RETURN 1 AS ok',
            {
                'old': 'agent_task:read',
                'new': 'ticket:read',
                'role': self.role,
            },
            ['ok'],
        )

    async def _cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (r:Role {{slug: {role}}}) DETACH DELETE r RETURN 1 AS ok',
            {'role': self.role},
            ['ok'],
        )
        await self.graph.close()

    async def _grants(self) -> list[str]:
        records = await self.graph.execute(
            'MATCH (:Role {{slug: {role}}})-[:GRANTS]->(p:Permission) '
            'RETURN p.name AS name',
            {'role': self.role},
            ['name'],
        )
        return sorted(graph.parse_agtype(r['name']) for r in records)

    async def test_the_role_gets_the_new_name(self) -> None:
        for _ in range(2):  # a second run changes nothing
            await seed.cleanup_retired_permissions(self.graph)
            self.assertEqual(await self._grants(), ['ticket:read'])
        records = await self.graph.execute(
            "MATCH (p:Permission {{name: 'agent_task:read'}}) "
            'RETURN count(p) AS n',
            {},
            ['n'],
        )
        self.assertEqual(graph.parse_agtype(records[0]['n']), 0)
