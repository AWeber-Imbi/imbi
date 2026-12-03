"""Service accounts that an organization owns, against the real graph.

The user is a member of ``org`` only. ``other`` owns its own account.
"""

import datetime
import typing
import unittest
import uuid
from unittest import mock

import httpx
import psycopg
from psycopg import sql

from apps.api.tests import support
from imbi.api import harness, models
from imbi.api.auth import permissions
from imbi.common import graph, settings
from imbi.common.auth import permissions as common_permissions
from imbi.common.graph import initializer

# ``service_account:create``, ``:update`` and ``:delete`` are platform
# permissions; an organization role has ``service_account:manage``.
SA_PERMISSIONS = frozenset({'service_account:manage', 'service_account:read'})


class OrgServiceAccountsTestCase(support.SharedAppAsyncTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        suffix = uuid.uuid4().hex[:10]
        self.org = f'osa-{suffix}'
        self.other = f'osa-other-{suffix}'
        self.role = f'osa-admin-{suffix}'
        self.platform = f'osa-platform-{suffix}'
        self.email = f'osa-{suffix}@example.com'
        self.other_sa = f'osa-theirs-{suffix}'
        self.slug = f'osa-bot-{suffix}'
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self._run(
            """
            CREATE (:Organization {{id: {org}, slug: {org}, name: {org}}})
            CREATE (x:Organization {{id: {other}, slug: {other},
                                     name: {other}}})
            CREATE (:Role {{slug: {role}, name: {role}}})
            CREATE (:Role {{slug: {platform}, name: {platform},
                            platform: true}})
            CREATE (s:ServiceAccount {{slug: {other_sa}, display_name: 'X',
                                       is_active: true, org_id: {other}}})
            CREATE (s)-[:MEMBER_OF {{role: {role}}}]->(x)
            RETURN 1 AS ok
            """,
            org=self.org,
            other=self.other,
            role=self.role,
            platform=self.platform,
            other_sa=self.other_sa,
        )
        await self._run(
            'MATCH (o:Organization {{slug: {org}}})'
            ' CREATE (u:User {{email: {email}, display_name: "Org Admin",'
            ' is_active: true}})-[:MEMBER_OF {{role: {role}}}]->(o)'
            ' RETURN 1 AS ok',
            email=self.email,
            org=self.org,
            role=self.role,
        )

        self.permissions = set(SA_PERMISSIONS)
        self.user = user = models.User(
            email=self.email,
            display_name='Org Admin',
            is_active=True,
            is_admin=False,
            created_at=datetime.datetime.now(datetime.UTC),
        )

        async def current_user() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=user,
                session_id='test-session',
                auth_method='jwt',
                permissions=set(self.permissions),
            )

        runners = mock.AsyncMock(spec=harness.HarnessStore)
        runners.pool_names_of_service_account.return_value = []
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = current_user
        overrides[graph._inject_graph] = lambda: self.graph
        overrides[harness._inject_store] = lambda: runners
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )

    async def _run(self, query: str, **params: typing.Any) -> list[typing.Any]:
        records = await self.graph.execute(query, params, ['ok'])
        return [graph.parse_agtype(r['ok']) for r in records]

    async def _cleanup(self) -> None:
        await self.client.aclose()
        await self._run(
            'MATCH (n) WHERE n.slug IN {slugs} OR n.email = {email}'
            ' OPTIONAL MATCH (n)<-[:OWNED_BY]-(c)'
            ' DETACH DELETE c, n RETURN 1 AS ok',
            slugs=[
                self.org,
                self.other,
                self.role,
                self.platform,
                self.other_sa,
                self.slug,
            ],
            email=self.email,
        )
        await self.graph.close()

    def _base(self, org: str | None = None) -> str:
        return f'/organizations/{org or self.org}/service-accounts'

    async def _create(self, role: str | None = None) -> httpx.Response:
        return await self.client.post(
            self._base(),
            json={
                'slug': self.slug,
                'display_name': 'Bot',
                'role_slug': role or self.role,
            },
        )

    async def test_lifecycle_in_own_organization(self) -> None:
        created = await self._create()
        self.assertEqual(created.status_code, 201, created.text)
        owner = await self._run(
            'MATCH (s:ServiceAccount {{slug: {slug}}}) RETURN s.org_id AS ok',
            slug=self.slug,
        )
        self.assertEqual(owner, [self.org])

        listed = await self.client.get(self._base())
        self.assertEqual(listed.status_code, 200, listed.text)
        self.assertEqual([a['slug'] for a in listed.json()], [self.slug])

        url = f'{self._base()}/{self.slug}'
        got = await self.client.get(url)
        self.assertEqual(got.status_code, 200, got.text)
        self.assertEqual(got.json()['organizations'][0]['role'], self.role)

        patched = await self.client.patch(
            url,
            json=[{'op': 'replace', 'path': '/display_name', 'value': 'B2'}],
        )
        self.assertEqual(patched.status_code, 200, patched.text)
        owner = await self._run(
            'MATCH (s:ServiceAccount {{slug: {slug}}}) RETURN s.org_id AS ok',
            slug=self.slug,
        )
        self.assertEqual(owner, [self.org], 'PATCH must keep the owner')

        role = await self.client.patch(
            f'{url}/role',
            json=[{'op': 'replace', 'path': '/role_slug', 'value': 'x'}],
        )
        self.assertEqual(role.status_code, 404, role.text)
        for value, status in ((self.platform, 403), (self.role, 204)):
            role = await self.client.patch(
                f'{url}/role',
                json=[{'op': 'replace', 'path': '/role_slug', 'value': value}],
            )
            self.assertEqual(role.status_code, status, role.text)

        key = await self.client.post(f'{url}/api-keys', json={'name': 'ci'})
        self.assertEqual(key.status_code, 201, key.text)
        credential = await self.client.post(
            f'{url}/client-credentials', json={'name': 'ci'}
        )
        self.assertEqual(credential.status_code, 201, credential.text)

        deleted = await self.client.delete(url)
        self.assertEqual(deleted.status_code, 204, deleted.text)
        self.assertEqual((await self.client.get(url)).status_code, 404)

    async def test_account_of_another_organization_is_not_found(
        self,
    ) -> None:
        listed = await self.client.get(self._base())
        self.assertNotIn(self.other_sa, {a['slug'] for a in listed.json()})
        url = f'{self._base()}/{self.other_sa}'
        patch = [{'op': 'replace', 'path': '/display_name', 'value': 'Y'}]
        role = [{'op': 'replace', 'path': '/role_slug', 'value': self.role}]
        for response in (
            await self.client.get(url),
            await self.client.patch(url, json=patch),
            await self.client.patch(f'{url}/role', json=role),
            await self.client.delete(url),
            await self.client.get(f'{url}/api-keys'),
            await self.client.post(f'{url}/api-keys', json={'name': 'x'}),
            await self.client.get(f'{url}/client-credentials'),
            await self.client.post(
                f'{url}/client-credentials', json={'name': 'x'}
            ),
        ):
            self.assertEqual(response.status_code, 404, response.text)
        names = await self._run(
            'MATCH (s:ServiceAccount {{slug: {slug}}}) RETURN s.display_name'
            ' AS ok',
            slug=self.other_sa,
        )
        self.assertEqual(names, ['X'])

    async def test_non_member_is_refused(self) -> None:
        for response in (
            await self.client.get(self._base(self.other)),
            await self.client.get(f'{self._base(self.other)}/{self.other_sa}'),
        ):
            self.assertEqual(response.status_code, 403, response.text)

    async def test_permissions_limit_the_routes(self) -> None:
        # The test app gives the caller these permissions in the
        # organization (support._given_permissions).
        self.permissions = {'service_account:read'}
        self.assertEqual(
            (await self.client.get(self._base())).status_code, 200
        )
        created = await self._create()
        self.assertEqual(created.status_code, 403, created.text)
        self.permissions = set()
        listed = await self.client.get(self._base())
        self.assertEqual(listed.status_code, 403, listed.text)

    async def test_platform_and_internal_roles_are_refused(self) -> None:
        for role in (self.platform, common_permissions.SCHEDULER_ACCOUNT):
            await self._run(
                'MERGE (:Role {{slug: {role}}}) RETURN 1 AS ok', role=role
            )
            created = await self._create(role)
            self.assertEqual(created.status_code, 403, created.text)
        self.assertEqual(
            await self._run(
                'MATCH (s:ServiceAccount {{slug: {slug}}}) RETURN 1 AS ok',
                slug=self.slug,
            ),
            [],
        )

    async def test_role_must_not_grant_more_than_the_caller(self) -> None:
        await self._run(
            'MATCH (r:Role {{slug: {role}}})'
            ' MERGE (p:Permission {{name: "project:delete"}})'
            ' MERGE (r)-[:GRANTS]->(p) RETURN 1 AS ok',
            role=self.role,
        )
        created = await self._create()
        self.assertEqual(created.status_code, 403, created.text)
        self.assertIn('project:delete', created.text)
        self.permissions |= {'project:delete'}
        self.assertEqual((await self._create()).status_code, 201)

    async def test_account_stronger_than_the_caller_is_refused(
        self,
    ) -> None:
        strong = f'{self.role}-strong'
        await self._run(
            'MATCH (o:Organization {{slug: {org}}})'
            ' MERGE (p:Permission {{name: "project:delete"}})'
            ' CREATE (r:Role {{slug: {strong}, name: {strong}}})'
            ' CREATE (r)-[:GRANTS]->(p)'
            ' CREATE (s:ServiceAccount {{slug: {slug}, display_name: "S",'
            ' is_active: true, org_id: o.id}})'
            ' CREATE (s)-[:MEMBER_OF {{role: {strong}}}]->(o)'
            ' RETURN 1 AS ok',
            org=self.org,
            strong=strong,
            slug=self.slug,
        )
        self.addAsyncCleanup(
            self._run,
            'MATCH (r:Role {{slug: {strong}}}) DETACH DELETE r RETURN 1 AS ok',
            strong=strong,
        )
        url = f'{self._base()}/{self.slug}'
        patch = [{'op': 'replace', 'path': '/display_name', 'value': 'T'}]
        role = [{'op': 'replace', 'path': '/role_slug', 'value': self.role}]

        async def changes() -> list[httpx.Response]:
            return [
                await self.client.post(f'{url}/api-keys', json={'name': 'k'}),
                await self.client.post(
                    f'{url}/client-credentials', json={'name': 'c'}
                ),
                await self.client.patch(url, json=patch),
                await self.client.patch(f'{url}/role', json=role),
            ]

        for response in [*await changes(), await self.client.delete(url)]:
            self.assertEqual(response.status_code, 403, response.text)
        # Reads stay allowed.
        self.assertEqual((await self.client.get(url)).status_code, 200)
        keys = await self.client.get(f'{url}/api-keys')
        self.assertEqual(keys.status_code, 200, keys.text)

        # A caller who holds the permissions of the role can change it.
        self.permissions |= {'project:delete'}
        for response in await changes():
            self.assertIn(response.status_code, (200, 201, 204), response.text)
        # Now the account has the weaker role: the caller without
        # project:delete can delete it.
        self.permissions -= {'project:delete'}
        deleted = await self.client.delete(url)
        self.assertEqual(deleted.status_code, 204, deleted.text)

    async def test_slug_is_unique(self) -> None:
        self.assertEqual((await self._create()).status_code, 201)
        self.assertEqual((await self._create()).status_code, 409)
        # The slug identifies the principal in tokens, so another
        # organization cannot use it either. The global routes are for
        # a platform operator.
        self.user.is_admin = True
        taken = await self.client.post(
            '/service-accounts',
            json={
                'slug': self.other_sa,
                'display_name': 'Copy',
                'organization_slug': self.org,
                'role_slug': self.role,
            },
        )
        self.assertEqual(taken.status_code, 409, taken.text)

    async def test_patch_keeps_the_owner(self) -> None:
        self.assertEqual((await self._create()).status_code, 201)
        patched = await self.client.patch(
            f'{self._base()}/{self.slug}',
            json=[{'op': 'replace', 'path': '/display_name', 'value': 'New'}],
        )
        self.assertEqual(patched.status_code, 200, patched.text)
        owner = await self._run(
            'MATCH (s:ServiceAccount {{slug: {slug}}})'
            ' RETURN s.org_id IS NOT NULL AS ok',
            slug=self.slug,
        )
        self.assertEqual(owner, [True])

    async def test_second_organization_removes_the_owner(self) -> None:
        self.assertEqual((await self._create()).status_code, 201)
        self.user.is_admin = True
        added = await self.client.post(
            f'/service-accounts/{self.slug}/organizations',
            json={'organization_slug': self.other, 'role_slug': self.role},
        )
        self.assertEqual(added.status_code, 204, added.text)
        owner = await self._run(
            'MATCH (s:ServiceAccount {{slug: {slug}}}) RETURN s.org_id AS ok',
            slug=self.slug,
        )
        self.assertEqual(owner, [None])
        got = await self.client.get(f'{self._base()}/{self.slug}')
        self.assertEqual(got.status_code, 404, got.text)

    async def test_removal_from_the_owner_clears_the_owner(self) -> None:
        self.assertEqual((await self._create()).status_code, 201)
        self.user.is_admin = True
        removed = await self.client.delete(
            f'/service-accounts/{self.slug}/organizations/{self.org}'
        )
        self.assertEqual(removed.status_code, 204, removed.text)
        owner = await self._run(
            'MATCH (s:ServiceAccount {{slug: {slug}}}) RETURN s.org_id AS ok',
            slug=self.slug,
        )
        self.assertEqual(owner, [None])
        self.user.is_admin = False
        got = await self.client.get(f'{self._base()}/{self.slug}')
        self.assertEqual(got.status_code, 404, got.text)


class BackfillTestCase(unittest.IsolatedAsyncioTestCase):
    """The startup backfill, in a transaction that is rolled back."""

    async def test_member_of_exactly_one_organization(self) -> None:
        postgres = settings.Postgres()
        suffix = uuid.uuid4().hex[:10]
        await graph.initialize()
        async with await psycopg.AsyncConnection.connect(
            str(postgres.url)
        ) as conn:
            await conn.execute('SET search_path = ag_catalog, "$user", public')

            async def cypher(query: str) -> list[typing.Any]:
                cursor = await conn.execute(
                    sql.SQL(
                        'SELECT * FROM cypher({graph}, $$ {query} $$)'
                        ' AS (n agtype)'
                    ).format(
                        graph=sql.Literal(postgres.graph_name),
                        query=sql.SQL(query),  # pyright: ignore[reportArgumentType]
                    )
                )
                return [
                    graph.parse_agtype(r[0]) for r in await cursor.fetchall()
                ]

            internal = common_permissions.SCHEDULER_ACCOUNT
            await cypher(
                f"MATCH (s:ServiceAccount {{slug: '{internal}'}})"
                ' DETACH DELETE s'
            )
            await cypher(
                f"CREATE (a:Organization {{id: 'a-{suffix}'}}),"
                f" (b:Organization {{id: 'b-{suffix}'}}),"
                f" (one:ServiceAccount {{slug: 'one-{suffix}'}}),"
                f" (two:ServiceAccount {{slug: 'two-{suffix}'}}),"
                f" (isa:ServiceAccount {{slug: '{internal}'}}),"
                ' (one)-[:MEMBER_OF]->(a), (two)-[:MEMBER_OF]->(a),'
                ' (two)-[:MEMBER_OF]->(b), (isa)-[:MEMBER_OF]->(a)'
            )
            async with conn.cursor() as cursor:
                await initializer.backfill_service_account_org_id(
                    cursor, postgres.graph_name
                )
            owners = {
                slug: await cypher(
                    f"MATCH (s:ServiceAccount {{slug: '{slug}'}})"
                    ' RETURN s.org_id'
                )
                for slug in (f'one-{suffix}', f'two-{suffix}', internal)
            }
            await conn.rollback()
        self.assertEqual(
            owners,
            {
                f'one-{suffix}': [f'a-{suffix}'],
                f'two-{suffix}': [None],
                internal: [None],
            },
        )
