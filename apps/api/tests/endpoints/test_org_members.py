"""Organization member routes and member-scoped reads, on the real
graph."""

import datetime
import typing
import uuid
from unittest import mock

import fastapi
import httpx

from apps.api.tests import support
from imbi.api import models
from imbi.api.auth import permissions
from imbi.api.endpoints import org_members
from imbi.common import graph
from imbi.common.auth import permissions as common_permissions

_MANAGE = 'organization:members:manage'


class OrgMembersTestCase(support.SharedAppAsyncTestCase):
    """Org A has the caller (role ``member``) and ``other``. Org B has
    ``stranger``. ``plat`` is a platform role."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        s = uuid.uuid4().hex[:10]
        self.a = f'oma-{s}'
        self.b = f'omb-{s}'
        self.role = f'omr-{s}'
        self.plat = f'omp-{s}'
        self.caller = f'caller-{s}@example.com'
        self.other = f'other-{s}@example.com'
        self.stranger = f'stranger-{s}@example.com'
        self.new = f'new-{s}@example.com'
        await graph.initialize()
        self.graph = graph.Graph()
        await self.graph.open()
        self.addAsyncCleanup(self._cleanup)
        await self.graph.execute(
            """
            CREATE (a:Organization {{id: {a}, slug: {a}, name: {a}}})
            CREATE (b:Organization {{id: {b}, slug: {b}, name: {b}}})
            CREATE (:Role {{slug: {role}, name: {role}}})
            CREATE (:Role {{slug: {plat}, name: {plat}, platform: true}})
            CREATE (c:User {{id: {caller}, email: {caller}, display_name: 'C',
                            is_active: true}})
            CREATE (o:User {{id: {other}, email: {other}, display_name: 'O',
                            is_active: true}})
            CREATE (x:User {{id: {stranger}, email: {stranger},
                            display_name: 'X', is_active: true}})
            CREATE (c)-[:MEMBER_OF {{role: {role}}}]->(a)
            CREATE (o)-[:MEMBER_OF {{role: {role}}}]->(a)
            CREATE (x)-[:MEMBER_OF {{role: {role}}}]->(b)
            RETURN 1 AS ok
            """,
            {
                'a': self.a,
                'b': self.b,
                'role': self.role,
                'plat': self.plat,
                'caller': self.caller,
                'other': self.other,
                'stranger': self.stranger,
            },
            ['ok'],
        )
        self.is_admin = False
        self.granted = {_MANAGE, 'organization:read', 'user:read'}

        async def current_user() -> permissions.AuthContext:
            return permissions.AuthContext(
                user=models.User(
                    email=self.caller,
                    display_name='C',
                    is_active=True,
                    is_admin=self.is_admin,
                    created_at=datetime.datetime.now(datetime.UTC),
                ),
                session_id='test-session',
                auth_method='jwt',
                permissions=set(self.granted),
            )

        self.mailer = (mock.Mock(), mock.Mock())
        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = current_user
        overrides[graph._inject_graph] = lambda: self.graph
        overrides[org_members._email] = lambda: self.mailer
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )

    async def _cleanup(self) -> None:
        await self.client.aclose()
        await self.graph.execute(
            'MATCH (n) WHERE n.slug IN {slugs} OR n.email IN {emails}'
            ' DETACH DELETE n RETURN 1 AS ok',
            {
                'slugs': [self.a, self.b, self.role, self.plat],
                'emails': [self.caller, self.other, self.stranger, self.new],
            },
            ['ok'],
        )
        await self.graph.close()

    async def _role_in(self, email: str, org: str) -> str | None:
        records = await self.graph.execute(
            'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->'
            '(:Organization {{slug: {org}}}) RETURN m.role AS role',
            {'email': email, 'org': org},
            ['role'],
        )
        return graph.parse_agtype(records[0]['role']) if records else None

    async def _patch_role(self, email: str, role: str) -> httpx.Response:
        return await self.client.patch(
            f'/organizations/{self.a}/members/{email}',
            json=[{'op': 'replace', 'path': '/role_slug', 'value': role}],
        )

    # Member routes

    async def test_add_existing_user(self) -> None:
        response = await self.client.post(
            f'/organizations/{self.a}/members',
            json={'email': self.stranger, 'role_slug': self.role},
        )
        self.assertEqual(response.status_code, 204, response.text)
        self.assertEqual(await self._role_in(self.stranger, self.a), self.role)

    async def test_add_unknown_user_is_404(self) -> None:
        response = await self.client.post(
            f'/organizations/{self.a}/members',
            json={'email': self.new, 'role_slug': self.role},
        )
        self.assertEqual(response.status_code, 404)

    async def test_change_role_and_remove(self) -> None:
        response = await self._patch_role(self.other, self.role)
        self.assertEqual(response.status_code, 204, response.text)
        response = await self.client.delete(
            f'/organizations/{self.a}/members/{self.other}'
        )
        self.assertEqual(response.status_code, 204, response.text)
        self.assertIsNone(await self._role_in(self.other, self.a))
        response = await self.client.delete(
            f'/organizations/{self.a}/members/{self.other}'
        )
        self.assertEqual(response.status_code, 404)

    async def test_membership_required(self) -> None:
        response = await self.client.post(
            f'/organizations/{self.b}/members',
            json={'email': self.other, 'role_slug': self.role},
        )
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(await self._role_in(self.other, self.b))

    async def test_permission_required(self) -> None:
        self.granted = {'organization:read', 'organization:update'}
        for response in (
            await self.client.post(
                f'/organizations/{self.a}/members',
                json={'email': self.stranger, 'role_slug': self.role},
            ),
            await self._patch_role(self.other, self.role),
            await self.client.delete(
                f'/organizations/{self.a}/members/{self.other}'
            ),
            await self.client.post(
                f'/organizations/{self.a}/members/invite',
                json={
                    'email': self.new,
                    'display_name': 'N',
                    'role_slug': self.role,
                },
            ),
        ):
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self._role_in(self.other, self.a), self.role)

    async def test_platform_role_refused(self) -> None:
        response = await self.client.post(
            f'/organizations/{self.a}/members',
            json={'email': self.stranger, 'role_slug': self.plat},
        )
        self.assertEqual(response.status_code, 403)
        response = await self._patch_role(self.other, self.plat)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._role_in(self.other, self.a), self.role)

    async def test_service_role_refused(self) -> None:
        """The internal service roles are refused by slug, even with no
        ``platform`` property."""
        db = mock.AsyncMock()
        db.execute.return_value = [{'platform': False}]
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await org_members._check_role(
                db, common_permissions.SCHEDULER_ACCOUNT
            )
        self.assertEqual(ctx.exception.status_code, 403)

    async def _invite_new(
        self, local_enabled: bool, reset: mock.AsyncMock | None = None
    ) -> tuple[mock.AsyncMock, mock.AsyncMock]:
        reset = reset or mock.AsyncMock()
        welcome = mock.AsyncMock()
        with (
            mock.patch.object(
                org_members.mailer, 'send_password_reset', reset
            ),
            mock.patch.object(
                org_members.mailer, 'send_welcome_email', welcome
            ),
            mock.patch.object(
                org_members.local_auth,
                'get_config',
                mock.AsyncMock(return_value=mock.Mock(enabled=local_enabled)),
            ),
            mock.patch.object(
                org_members.settings,
                'get_server_config',
                return_value=mock.Mock(ui_url='https://imbi.test'),
            ),
        ):
            response = await self.client.post(
                f'/organizations/{self.a}/members/invite',
                json={
                    'email': self.new,
                    'display_name': 'New',
                    'role_slug': self.role,
                },
            )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json(), {'email': self.new, 'created': True})
        return reset, welcome

    async def test_invite_new_local_user(self) -> None:
        reset, welcome = await self._invite_new(local_enabled=True)
        self.assertEqual(await self._role_in(self.new, self.a), self.role)
        users = await self.graph.match(models.User, {'email': self.new})
        self.assertIsNone(users[0].password_hash)
        self.assertFalse(users[0].is_admin)
        reset.assert_awaited_once()
        self.assertEqual(
            reset.await_args.kwargs['reset_url_base'],
            'https://imbi.test/reset-password',
        )
        welcome.assert_not_awaited()

    async def test_invite_new_sso_user(self) -> None:
        reset, welcome = await self._invite_new(local_enabled=False)
        reset.assert_not_awaited()
        welcome.assert_awaited_once()
        self.assertEqual(
            welcome.await_args.kwargs['login_url'], 'https://imbi.test/login'
        )

    async def test_invite_survives_mail_failure(self) -> None:
        await self._invite_new(
            local_enabled=True,
            reset=mock.AsyncMock(side_effect=OSError('smtp down')),
        )
        self.assertEqual(await self._role_in(self.new, self.a), self.role)

    async def test_invite_existing_user(self) -> None:
        send = mock.AsyncMock()
        with mock.patch.object(org_members.mailer, 'send_welcome_email', send):
            response = await self.client.post(
                f'/organizations/{self.a}/members/invite',
                json={
                    'email': self.stranger,
                    'display_name': 'Ignored',
                    'role_slug': self.role,
                },
            )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertFalse(response.json()['created'])
        self.assertEqual(await self._role_in(self.stranger, self.a), self.role)
        send.assert_not_awaited()

    async def test_invite_platform_role_refused(self) -> None:
        response = await self.client.post(
            f'/organizations/{self.a}/members/invite',
            json={
                'email': self.new,
                'display_name': 'New',
                'role_slug': self.plat,
            },
        )
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            await self.graph.match(models.User, {'email': self.new}), []
        )

    # Organization reads and the user list

    async def _slugs(self, response: httpx.Response) -> set[str]:
        self.assertEqual(response.status_code, 200, response.text)
        body: list[dict[str, typing.Any]] = response.json()
        return {o['slug'] for o in body}

    async def test_list_organizations_is_filtered(self) -> None:
        slugs = await self._slugs(await self.client.get('/organizations/'))
        self.assertIn(self.a, slugs)
        self.assertNotIn(self.b, slugs)
        self.is_admin = True
        slugs = await self._slugs(await self.client.get('/organizations/'))
        self.assertTrue({self.a, self.b} <= slugs)

    async def test_organization_reads_need_membership(self) -> None:
        for path in (
            f'/organizations/{self.b}',
            f'/organizations/{self.b}/members',
        ):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 403, path)
        response = await self.client.patch(
            f'/organizations/{self.b}',
            json=[{'op': 'replace', 'path': '/name', 'value': 'x'}],
        )
        self.assertEqual(response.status_code, 403)
        response = await self.client.get(f'/organizations/{self.a}/members')
        self.assertEqual(response.status_code, 200)
        emails = {m['email'] for m in response.json()}
        self.assertEqual(emails, {self.caller, self.other})

    async def test_organization_update_uses_role_in_org(self) -> None:
        response = await self.client.patch(
            f'/organizations/{self.a}',
            json=[{'op': 'replace', 'path': '/name', 'value': 'x'}],
        )
        self.assertEqual(response.status_code, 403)

    async def test_platform_operator_reads_any_organization(self) -> None:
        self.is_admin = True
        response = await self.client.get(f'/organizations/{self.b}/members')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            {m['email'] for m in response.json()}, {self.stranger}
        )

    async def test_list_users_is_filtered(self) -> None:
        response = await self.client.get('/users/')
        self.assertEqual(response.status_code, 200, response.text)
        emails = {u['email'] for u in response.json()}
        self.assertTrue({self.caller, self.other} <= emails)
        self.assertNotIn(self.stranger, emails)
        self.is_admin = True
        response = await self.client.get('/users/')
        emails = {u['email'] for u in response.json()}
        self.assertIn(self.stranger, emails)
