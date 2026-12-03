"""Permissions on the routes of one organization (issue #455)."""

import datetime
import fnmatch
import unittest
import uuid
from collections import abc
from unittest import mock

import fastapi
import httpx
from fastapi.dependencies import utils as dependencies_utils

from apps.api.tests import support
from imbi.api import scoring
from imbi.api.auth import organizations, permissions
from imbi.api.harness import auth as harness_auth
from imbi.common import graph, models


class OrgPermissionsTestCase(unittest.IsolatedAsyncioTestCase):
    """A user who can write in org A and only read in org B."""

    async def asyncSetUp(self) -> None:
        suffix = uuid.uuid4().hex[:10]
        self.org_a = f'perm-a-{suffix}'
        self.org_b = f'perm-b-{suffix}'
        self.email = f'perm-{suffix}@example.com'
        self.read = f'perm{suffix}:read'
        self.write = f'perm{suffix}:write'
        self.ids = [
            self.org_a,
            self.org_b,
            self.email,
            f'writer-{suffix}',
            f'reader-{suffix}',
            self.read,
            self.write,
        ]
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (a:Organization {{id: {a}, slug: {a}, name: {a}}})
            CREATE (b:Organization {{id: {b}, slug: {b}, name: {b}}})
            CREATE (pr:Permission {{id: {read}, name: {read}}})
            CREATE (pw:Permission {{id: {write}, name: {write}}})
            CREATE (rr:Role {{id: {reader}, slug: {reader}}})
            CREATE (rw:Role {{id: {writer}, slug: {writer}}})
            CREATE (rr)-[:GRANTS]->(pr)
            CREATE (rw)-[:GRANTS]->(pw)
            CREATE (rw)-[:INHERITS_FROM]->(rr)
            CREATE (u:User {{id: {email}, email: {email},
                             display_name: 'P', is_active: true}})
            CREATE (u)-[:MEMBER_OF {{role: {writer}}}]->(a)
            CREATE (u)-[:MEMBER_OF {{role: {reader}}}]->(b)
            RETURN 1 AS ok
            """,
            {
                'a': self.org_a,
                'b': self.org_b,
                'read': self.read,
                'write': self.write,
                'reader': f'reader-{suffix}',
                'writer': f'writer-{suffix}',
                'email': self.email,
            },
            ['ok'],
        )

    async def _cleanup(self) -> None:
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': self.ids},
            ['ok'],
        )
        await self.graph.close()

    def auth(self, granted: set[str]) -> permissions.AuthContext:
        return permissions.AuthContext(
            user=models.User(
                id=self.email,
                email=self.email,
                display_name='P',
                is_active=True,
                is_admin=False,
                created_at=datetime.datetime.now(datetime.UTC),
            ),
            session_id='s',
            auth_method='jwt',
            permissions=granted,
        )

    async def test_check_member_keeps_only_the_role_in_that_org(self) -> None:
        both = {self.read, self.write}
        auth = self.auth(set(both))
        await organizations.check_member(self.org_b, self.graph, auth)
        self.assertEqual(auth.permissions, {self.read})
        auth = self.auth(set(both))
        await organizations.check_member(self.org_a, self.graph, auth)
        self.assertEqual(auth.permissions, both)

    async def _scheduler_in_both_orgs(self) -> permissions.AuthContext:
        """A service account that writes in both orgs, as the scheduler's."""
        slug = f'sched-{uuid.uuid4().hex[:10]}'
        self.ids.append(slug)
        await self.graph.execute(
            """
            MATCH (a:Organization {{slug: {a}}}),
                  (b:Organization {{slug: {b}}})
            CREATE (s:ServiceAccount {{id: {slug}, slug: {slug},
                                       display_name: 'S', is_active: true}})
            CREATE (s)-[:MEMBER_OF {{role: {writer}}}]->(a)
            CREATE (s)-[:MEMBER_OF {{role: {writer}}}]->(b)
            RETURN 1 AS ok
            """,
            {
                'a': self.org_a,
                'b': self.org_b,
                'slug': slug,
                'writer': self.ids[3],
            },
            ['ok'],
        )
        return permissions.AuthContext(
            service_account=models.ServiceAccount(
                id=slug,
                slug=slug,
                display_name='S',
                is_active=True,
            ),
            session_id='s',
            auth_method='client_credentials',
            permissions={self.read, self.write},
        )

    async def test_scheduler_gets_only_the_accountable_role(self) -> None:
        # The account can write in org B; the accountable user only reads.
        auth = await self._scheduler_in_both_orgs()
        auth.on_behalf_of = ('User', 'email', self.email)
        await organizations.check_member(self.org_b, self.graph, auth)
        self.assertEqual(auth.permissions, {self.read})

    async def test_org_permissions_also_limits_a_scheduler_request(
        self,
    ) -> None:
        # Routes that call org_permissions directly (prompts, users) get
        # the same limit as check_member.
        auth = await self._scheduler_in_both_orgs()
        auth.on_behalf_of = ('User', 'email', self.email)
        self.assertEqual(
            {self.read},
            await organizations.org_permissions(self.graph, auth, self.org_b),
        )

    async def test_scheduler_refused_where_accountable_is_no_member(
        self,
    ) -> None:
        auth = await self._scheduler_in_both_orgs()
        outsider = f'out-{uuid.uuid4().hex[:10]}@example.com'
        self.ids.append(outsider)
        await self.graph.execute(
            """
            MATCH (a:Organization {{slug: {a}}})
            CREATE (u:User {{id: {email}, email: {email},
                             display_name: 'O', is_active: true}})
            CREATE (u)-[:MEMBER_OF {{role: {writer}}}]->(a)
            RETURN 1 AS ok
            """,
            {'a': self.org_a, 'email': outsider, 'writer': self.ids[3]},
            ['ok'],
        )
        auth.on_behalf_of = ('User', 'email', outsider)
        with self.assertRaises(fastapi.HTTPException) as raised:
            await organizations.check_member(self.org_b, self.graph, auth)
        self.assertEqual(403, raised.exception.status_code)
        auth.on_behalf_of = ('User', 'email', outsider)
        auth.permissions = {self.read, self.write}
        await organizations.check_member(self.org_a, self.graph, auth)
        self.assertEqual({self.read, self.write}, auth.permissions)

    async def test_api_key_scopes_still_limit(self) -> None:
        auth = self.auth({self.read})
        self.assertEqual(
            await organizations.org_permissions(self.graph, auth, self.org_a),
            {self.read},
        )

    async def test_member_org_id_caches_only_a_positive_result(
        self,
    ) -> None:
        """Issue #1112: a cache hit makes no graph query."""
        store: dict[str, str] = {}
        client = mock.AsyncMock()
        client.get.side_effect = store.get
        client.set.side_effect = lambda k, v, **_: store.__setitem__(k, v)
        both = {self.read, self.write}
        no_db = mock.AsyncMock()
        no_db.execute.side_effect = AssertionError('graph queried')
        with mock.patch.object(
            organizations.valkey, 'get_client', return_value=client
        ):
            auth = self.auth(set(both))
            org_id = await organizations.cached_member_org_id(
                self.org_b, self.graph, auth
            )
            self.assertEqual(auth.permissions, {self.read})
            auth = self.auth(set(both))
            self.assertEqual(
                await organizations.cached_member_org_id(
                    self.org_b, no_db, auth
                ),
                org_id,
            )
            self.assertEqual(auth.permissions, {self.read})
            # Other API key scopes do not share the entry.
            auth = self.auth({self.read})
            with self.assertRaises(AssertionError):
                await organizations.cached_member_org_id(
                    self.org_b, no_db, auth
                )
            # A refusal is not kept.
            await self.graph.execute(
                'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->'
                '(:Organization {{slug: {a}}}) DELETE m RETURN 1 AS ok',
                {'email': self.email, 'a': self.org_a},
                ['ok'],
            )
            for _ in range(2):
                with self.assertRaises(fastapi.HTTPException) as ctx:
                    await organizations.cached_member_org_id(
                        self.org_a, self.graph, self.auth(set(both))
                    )
                self.assertEqual(ctx.exception.status_code, 403)
            self.assertEqual(len(store), 1)

    async def test_cached_member_org_id_ignores_a_malformed_entry(
        self,
    ) -> None:
        """A malformed entry falls back to the graph check, which
        narrows the original permissions."""
        both = {self.read, self.write}
        key = organizations._member_cache_key(self.org_b, self.auth(both))
        bad = [
            'not json',
            '{"org_id": "x"}',
            '{"org_id": "x", "permissions": "ab"}',
            '{"org_id": "", "permissions": []}',
            '{"org_id": 1, "permissions": []}',
            '{"org_id": "x", "permissions": [1]}',
            '{"org_id": "x", "permissions": []}',
            # Past its deadline, as after a slow write.
            '{"org_id": "x", "permissions": [], "expires_at": 0}',
        ]
        for raw in bad:
            client = mock.AsyncMock()
            client.get.side_effect = {key: raw}.get
            with mock.patch.object(
                organizations.valkey, 'get_client', return_value=client
            ):
                auth = self.auth(set(both))
                org_id = await organizations.cached_member_org_id(
                    self.org_b, self.graph, auth
                )
            self.assertEqual(org_id, self.org_b, raw)
            self.assertEqual(auth.permissions, {self.read}, raw)

    async def test_cached_member_org_id_ttl_counts_from_the_read(
        self,
    ) -> None:
        """The entry lives for the TTL less the graph read time, and is
        not written when the read took the whole TTL."""

        # A controlled clock: the graph read takes 0.2 seconds.
        now = [1000.0]

        async def slow_check(*_: object) -> str:
            now[0] += 0.2
            return self.org_b

        # A TTL longer than the 0.2 second read, and one shorter.
        for ttl, expect_write in ((1, True), (0.1, False)):
            client = mock.AsyncMock()
            client.get.return_value = None
            started = now[0]
            with (
                mock.patch.object(
                    organizations.valkey, 'get_client', return_value=client
                ),
                mock.patch.object(organizations, 'check_member', slow_check),
                mock.patch.object(
                    organizations, 'MEMBER_CACHE_TTL_SECONDS', ttl
                ),
                mock.patch.object(
                    organizations.time, 'time', side_effect=lambda: now[0]
                ),
            ):
                await organizations.cached_member_org_id(
                    self.org_b, self.graph, self.auth({self.read})
                )
            if expect_write:
                # int() of a float difference can round 800 down by one.
                self.assertAlmostEqual(
                    client.set.call_args.kwargs['px'], 800, delta=1
                )
                # The entry also ends the TTL after the read started, so a
                # slow write cannot make it live longer.
                entry = organizations._CachedMembership.model_validate_json(
                    client.set.call_args.args[1]
                )
                self.assertEqual(entry.expires_at, started + ttl)
            else:
                client.set.assert_not_called()

    async def test_forget_member_cache_drops_the_slug_entries(self) -> None:
        """An organization delete or rename removes the entries of that
        slug only, not those of a slug that starts with it."""
        keep = [
            f'imbi:org-member:{self.org_a}-2:u:s',
            f'imbi:org-member:{self.org_b}:u:s',
        ]
        store = dict.fromkeys([f'imbi:org-member:{self.org_a}:u:s', *keep])

        async def scan_iter(match: str) -> abc.AsyncIterator[str]:
            for key in list(store):
                if fnmatch.fnmatchcase(key, match):
                    yield key

        client = mock.MagicMock()
        client.scan_iter = scan_iter
        client.delete = mock.AsyncMock(
            side_effect=lambda *keys: [store.pop(k) for k in keys]
        )
        with mock.patch.object(
            organizations.valkey, 'get_client', return_value=client
        ):
            await organizations.forget_member_cache(self.org_a)
        self.assertEqual(sorted(store), sorted(keep))


class ProjectDeliveryRoutesTestCase(unittest.IsolatedAsyncioTestCase):
    """Deploy and sync routes use the role in the path organization only.

    The user is a developer in org A and read-only in org B, so the
    union of their roles has every write permission these routes need.
    """

    write = (
        'project:deployment:write',
        'project:commits:write',
        'project:pull-requests:write',
    )

    async def asyncSetUp(self) -> None:
        suffix = uuid.uuid4().hex[:10]
        self.org_a = f'dlv-a-{suffix}'
        self.org_b = f'dlv-b-{suffix}'
        self.project_a = f'dlv-pa-{suffix}'
        self.project_b = f'dlv-pb-{suffix}'
        self.email = f'dlv-{suffix}@example.com'
        writer, reader = f'dlv-dev-{suffix}', f'dlv-ro-{suffix}'
        self.ids = [
            self.org_a,
            self.org_b,
            self.project_a,
            self.project_b,
            f'dlv-ta-{suffix}',
            f'dlv-tb-{suffix}',
            self.email,
            writer,
            reader,
        ]
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (a:Organization {{id: {a}, slug: {a}, name: {a}}})
            CREATE (b:Organization {{id: {b}, slug: {b}, name: {b}}})
            CREATE (ta:Team {{id: {ta}, slug: {ta}, name: {ta}}})
            CREATE (tb:Team {{id: {tb}, slug: {tb}, name: {tb}}})
            CREATE (ta)-[:BELONGS_TO]->(a)
            CREATE (tb)-[:BELONGS_TO]->(b)
            CREATE (pa:Project {{id: {pa}, slug: {pa}, name: {pa}}})
            CREATE (pb:Project {{id: {pb}, slug: {pb}, name: {pb}}})
            CREATE (pa)-[:OWNED_BY]->(ta)
            CREATE (pb)-[:OWNED_BY]->(tb)
            CREATE (rw:Role {{id: {writer}, slug: {writer}}})
            CREATE (rr:Role {{id: {reader}, slug: {reader}}})
            CREATE (u:User {{id: {email}, email: {email},
                             display_name: 'D', is_active: true}})
            CREATE (u)-[:MEMBER_OF {{role: {writer}}}]->(a)
            CREATE (u)-[:MEMBER_OF {{role: {reader}}}]->(b)
            RETURN 1 AS ok
            """,
            {
                'a': self.org_a,
                'b': self.org_b,
                'ta': f'dlv-ta-{suffix}',
                'tb': f'dlv-tb-{suffix}',
                'pa': self.project_a,
                'pb': self.project_b,
                'writer': writer,
                'reader': reader,
                'email': self.email,
            },
            ['ok'],
        )
        # Permission nodes are shared with the seeded roles: merge them
        # and never delete them.
        for name in (*self.write, 'project:deployment:read'):
            await self.graph.execute(
                """
                MERGE (p:Permission {{name: {name}}})
                WITH p
                MATCH (r:Role) WHERE r.slug IN {roles}
                  AND (r.slug = {writer} OR {name} ENDS WITH ':read')
                MERGE (r)-[:GRANTS]->(p)
                RETURN 1 AS ok
                """,
                {
                    'name': name,
                    'roles': [writer, reader],
                    'writer': writer,
                },
                ['ok'],
            )

        user = models.User(
            id=self.email,
            email=self.email,
            display_name='D',
            is_active=True,
            is_admin=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        async def current_user() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=user,
                session_id='s',
                auth_method='jwt',
                permissions={*self.write, 'project:deployment:read'},
            )

        self.test_app = support.shared_app()
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = current_user
        overrides[graph._inject_graph] = lambda: self.graph
        overrides[scoring._inject_optional_client] = lambda: None
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )
        # Past the authorization dependencies, every route stops here.
        reached = fastapi.HTTPException(status_code=418)
        for target in (
            'imbi.api.endpoints.project_deployments._trigger_deployment',
            'imbi.api.endpoints.project_commit_sync.resolve_capability',
            'imbi.api.endpoints.project_pr_sync.resolve_capability',
        ):
            patcher = mock.patch(target, side_effect=reached)
            patcher.start()
            self.addCleanup(patcher.stop)

    async def _cleanup(self) -> None:
        await self.client.aclose()
        self.test_app.dependency_overrides.clear()
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': self.ids},
            ['ok'],
        )
        await self.graph.close()

    async def post_all(self, org: str, project: str) -> list[int]:
        base = f'/organizations/{org}/projects/{project}'
        deploy = {
            'action': 'deploy',
            'environment': 'staging',
            'committish': 'abc1234',
        }
        return [
            (
                await self.client.post(f'{base}/deployments', json=deploy)
            ).status_code,
            (await self.client.post(f'{base}/commits/sync')).status_code,
            (await self.client.post(f'{base}/pull-requests/sync')).status_code,
        ]

    async def test_write_in_the_developer_org(self) -> None:
        self.assertEqual(
            await self.post_all(self.org_a, self.project_a), [418] * 3
        )

    async def test_no_write_in_the_read_only_org(self) -> None:
        self.assertEqual(
            await self.post_all(self.org_b, self.project_b), [403] * 3
        )

    async def test_project_of_another_org_is_not_found(self) -> None:
        self.assertEqual(
            await self.post_all(self.org_b, self.project_a), [404] * 3
        )


class DocumentRoutesTestCase(unittest.IsolatedAsyncioTestCase):
    """A document write uses the role in the path organization only.

    The user can write documents in org A and only read them in org B.
    No dependency override replaces ``member_org_id``.
    """

    async def asyncSetUp(self) -> None:
        suffix = uuid.uuid4().hex[:10]
        self.org_a = f'doc-a-{suffix}'
        self.org_b = f'doc-b-{suffix}'
        self.email = f'doc-{suffix}@example.com'
        writer, reader = f'doc-dev-{suffix}', f'doc-ro-{suffix}'
        self.ids = [self.org_a, self.org_b, self.email, writer, reader]
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (a:Organization {{id: {a}, slug: {a}, name: {a}}})
            CREATE (b:Organization {{id: {b}, slug: {b}, name: {b}}})
            CREATE (rw:Role {{id: {writer}, slug: {writer}}})
            CREATE (rr:Role {{id: {reader}, slug: {reader}}})
            CREATE (u:User {{id: {email}, email: {email},
                             display_name: 'D', is_active: true}})
            CREATE (u)-[:MEMBER_OF {{role: {writer}}}]->(a)
            CREATE (u)-[:MEMBER_OF {{role: {reader}}}]->(b)
            RETURN 1 AS ok
            """,
            {
                'a': self.org_a,
                'b': self.org_b,
                'writer': writer,
                'reader': reader,
                'email': self.email,
            },
            ['ok'],
        )
        # Permission nodes are shared with the seeded roles: merge them
        # and never delete them.
        for name in ('document:write', 'document:read'):
            await self.graph.execute(
                """
                MERGE (p:Permission {{name: {name}}})
                WITH p
                MATCH (r:Role) WHERE r.slug IN {roles}
                  AND (r.slug = {writer} OR {name} ENDS WITH ':read')
                MERGE (r)-[:GRANTS]->(p)
                RETURN 1 AS ok
                """,
                {
                    'name': name,
                    'roles': [writer, reader],
                    'writer': writer,
                },
                ['ok'],
            )

        user = models.User(
            id=self.email,
            email=self.email,
            display_name='D',
            is_active=True,
            is_admin=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        async def current_user() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=user,
                session_id='s',
                auth_method='jwt',
                permissions={'document:write', 'document:read'},
            )

        self.test_app = support.shared_app()
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = current_user
        overrides[graph._inject_graph] = lambda: self.graph
        self.addCleanup(overrides.clear)
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )
        self.addAsyncCleanup(self.client.aclose)
        # Past the authorization dependencies, the route stops here.
        patcher = mock.patch(
            'imbi.api.endpoints.documents.patch_document_impl',
            side_effect=fastapi.HTTPException(status_code=418),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    async def _cleanup(self) -> None:
        # Registered right after the graph opens, so it runs even when
        # setup fails before the client exists.
        await self.graph.execute(
            'MATCH (n) WHERE n.id IN {ids} DETACH DELETE n RETURN 1 AS ok',
            {'ids': self.ids},
            ['ok'],
        )
        await self.graph.close()

    async def patch(self, org: str) -> int:
        response = await self.client.patch(
            f'/organizations/{org}/documents/doc-1',
            json=[{'op': 'replace', 'path': '/title', 'value': 'T'}],
        )
        return response.status_code

    async def test_write_in_the_writer_org(self) -> None:
        self.assertEqual(await self.patch(self.org_a), 418)

    async def test_no_write_in_the_read_only_org(self) -> None:
        self.assertEqual(await self.patch(self.org_b), 403)


class ProjectRoutesUseProjectMemberTestCase(unittest.TestCase):
    """Each route under ``/projects`` checks membership of the path
    organization, and each route on one project also binds the project
    to it (issues #901, #910)."""

    def test_every_project_route_has_the_dependency(self) -> None:
        def calls(route: fastapi.routing.APIRoute) -> set[object]:
            flat = dependencies_utils.get_flat_dependant(route.dependant)
            return {d.call for d in flat.dependencies}

        missing = []
        for route in support.shared_app().routes:
            if not isinstance(route, fastapi.routing.APIRoute):
                continue
            if not route.path.startswith('/organizations/{org_slug}/projects'):
                continue
            needs = (
                organizations.member_project_org_id
                if '{project_id}' in route.path
                else organizations.member_org_id
            )
            if needs not in calls(route):
                missing.append(f'{sorted(route.methods)} {route.path}')
        self.assertEqual(missing, [])

    def test_every_org_route_checks_membership(self) -> None:
        """No route under ``/organizations/{org_slug}`` serves a caller
        who is not a member of that organization (org-scope audit
        2026-11-30, item 7). The harness ticket routes use their own
        check, for runner tokens; the upload file routes use one that
        also accepts the access cookie."""
        checks = {
            organizations.member_org_id,
            organizations.cached_member_org_id,
            organizations.cookie_member_org_id,
            harness_auth.harness_member_org_id,
        }
        missing = []
        for route in support.shared_app().routes:
            if not isinstance(route, fastapi.routing.APIRoute):
                continue
            if not route.path.startswith('/organizations/{org_slug}'):
                continue
            flat = dependencies_utils.get_flat_dependant(route.dependant)
            if not checks & {d.call for d in flat.dependencies}:
                missing.append(f'{sorted(route.methods)} {route.path}')
        self.assertEqual(missing, [])

    def test_every_project_route_checks_the_project_org(self) -> None:
        """No route under ``/organizations/{org_slug}/projects/
        {project_id}`` serves a project of another organization
        (#1132)."""
        prefix = '/organizations/{org_slug}/projects/{project_id}'
        missing = []
        for route in support.shared_app().routes:
            if not isinstance(route, fastapi.routing.APIRoute):
                continue
            if route.path != prefix and not route.path.startswith(
                prefix + '/'
            ):
                continue
            flat = dependencies_utils.get_flat_dependant(route.dependant)
            if organizations.member_project_org_id not in {
                d.call for d in flat.dependencies
            }:
                missing.append(f'{sorted(route.methods)} {route.path}')
        self.assertEqual(missing, [])

    def test_only_heartbeat_routes_use_the_cached_check(self) -> None:
        """Issue #1112: a removed member keeps a cached result for the
        TTL, so only the heartbeat routes and read-only GETs use it."""
        cached = []
        for route in support.shared_app().routes:
            if not isinstance(route, fastapi.routing.APIRoute):
                continue
            flat = dependencies_utils.get_flat_dependant(route.dependant)
            if organizations.cached_member_org_id in {
                d.call for d in flat.dependencies
            }:
                cached.extend(f'{m} {route.path}' for m in route.methods)
        prefix = '/organizations/{org_slug}/documents/{document_id}'
        self.assertEqual(
            sorted(cached),
            sorted(
                [
                    f'DELETE {prefix}/editing',
                    f'GET {prefix}/analytics',
                    f'GET {prefix}/analytics/readers',
                    f'GET {prefix}/editing',
                    f'POST {prefix}/read-events',
                    f'PUT {prefix}/editing',
                ]
            ),
        )
