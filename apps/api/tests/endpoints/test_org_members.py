"""Organization member routes and member-scoped reads, on the real
graph."""

import datetime
import typing
import uuid
from unittest import mock

import fastapi
import httpx

from apps.api.tests import support
from imbi.api import email as mailer
from imbi.api import models, settings
from imbi.api.auth import local_auth, permissions
from imbi.api.auth import organizations as org_auth
from imbi.api.email import dependencies as email_dependencies
from imbi.common import graph
from imbi.common.auth import permissions as common_permissions

_MANAGE = 'organization:members:manage'
#: support.SharedAppAsyncTestCase replaces the resolver in each test.
_REAL_ORG_PERMISSIONS = org_auth.org_permissions


class OrgMembersTestCase(support.SharedAppAsyncTestCase):
    """Org A has the caller and ``other`` (role ``role``, which grants
    ``low``) and ``boss`` (role ``high``, which inherits from ``role``
    and also grants ``high``). Org B has ``stranger``. ``plat`` is a
    platform role. The caller holds ``low`` but not ``high``."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        s = uuid.uuid4().hex[:10]
        self.a = f'oma-{s}'
        self.b = f'omb-{s}'
        self.role = f'omr-{s}'
        self.high = f'omh-{s}'
        self.plat = f'omp-{s}'
        self.low_perm = f'omtest:low-{s}'
        self.high_perm = f'omtest:high-{s}'
        self.caller = f'caller-{s}@example.com'
        self.other = f'other-{s}@example.com'
        self.boss = f'boss-{s}@example.com'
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
            CREATE (lp:Permission {{name: {low_perm}}})
            CREATE (hp:Permission {{name: {high_perm}}})
            CREATE (r:Role {{slug: {role}, name: {role}}})
            CREATE (h:Role {{slug: {high}, name: {high}}})
            CREATE (:Role {{slug: {plat}, name: {plat}, platform: true}})
            CREATE (r)-[:GRANTS]->(lp)
            CREATE (h)-[:GRANTS]->(hp)
            CREATE (h)-[:INHERITS_FROM]->(r)
            CREATE (c:User {{id: {caller}, email: {caller}, display_name: 'C',
                            is_active: true}})
            CREATE (o:User {{id: {other}, email: {other}, display_name: 'O',
                            is_active: true}})
            CREATE (k:User {{id: {boss}, email: {boss}, display_name: 'K',
                            is_active: true}})
            CREATE (x:User {{id: {stranger}, email: {stranger},
                            display_name: 'X', is_active: true}})
            CREATE (c)-[:MEMBER_OF {{role: {role}}}]->(a)
            CREATE (o)-[:MEMBER_OF {{role: {role}}}]->(a)
            CREATE (k)-[:MEMBER_OF {{role: {high}}}]->(a)
            CREATE (x)-[:MEMBER_OF {{role: {role}}}]->(b)
            RETURN 1 AS ok
            """,
            {
                'a': self.a,
                'b': self.b,
                'role': self.role,
                'high': self.high,
                'plat': self.plat,
                'low_perm': self.low_perm,
                'high_perm': self.high_perm,
                'caller': self.caller,
                'other': self.other,
                'boss': self.boss,
                'stranger': self.stranger,
            },
            ['ok'],
        )
        self.is_admin = False
        self.granted = {
            _MANAGE,
            'organization:read',
            'user:read',
            self.low_perm,
        }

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

        overrides = self.test_app.dependency_overrides
        overrides[permissions.get_current_user] = current_user
        overrides[graph._inject_graph] = lambda: self.graph
        overrides[email_dependencies._get_email_client] = lambda: mock.Mock()
        overrides[email_dependencies._get_template_manager] = (
            lambda: mock.Mock()
        )
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.test_app),
            base_url='http://test',
        )

    async def _cleanup(self) -> None:
        await self.client.aclose()
        await self.graph.execute(
            'MATCH (n) WHERE n.slug IN {slugs} OR n.email IN {emails}'
            ' OR n.name IN {perms}'
            ' DETACH DELETE n RETURN 1 AS ok',
            {
                'slugs': [self.a, self.b, self.role, self.high, self.plat],
                'emails': [
                    self.caller,
                    self.other,
                    self.boss,
                    self.stranger,
                    self.new,
                ],
                'perms': [self.low_perm, self.high_perm],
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

    async def _invite(
        self, email: str, role: str, org: str | None = None
    ) -> httpx.Response:
        return await self.client.post(
            f'/organizations/{org or self.a}/members/invite',
            json={'email': email, 'display_name': 'N', 'role_slug': role},
        )

    # Member routes

    async def test_add_route_is_gone(self) -> None:
        response = await self.client.post(
            f'/organizations/{self.a}/members',
            json={'email': self.stranger, 'role_slug': self.role},
        )
        self.assertEqual(response.status_code, 405)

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
        response = await self._invite(self.other, self.role, org=self.b)
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(await self._role_in(self.other, self.b))

    async def test_permission_required(self) -> None:
        self.granted = {'organization:read', 'organization:update'}
        for response in (
            await self._patch_role(self.other, self.role),
            await self.client.delete(
                f'/organizations/{self.a}/members/{self.other}'
            ),
            await self._invite(self.new, self.role),
        ):
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self._role_in(self.other, self.a), self.role)

    async def test_platform_role_refused(self) -> None:
        response = await self._invite(self.stranger, self.plat)
        self.assertEqual(response.status_code, 403)
        response = await self._patch_role(self.other, self.plat)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(await self._role_in(self.other, self.a), self.role)

    async def test_service_role_refused(self) -> None:
        """The internal service roles are refused by slug, even with no
        ``platform`` property."""
        db = mock.AsyncMock()
        db.execute.return_value = [{'platform': False, 'permissions': []}]
        with self.assertRaises(fastapi.HTTPException) as ctx:
            await org_auth.check_assignable_role(
                db,
                mock.Mock(is_admin=True),
                common_permissions.SCHEDULER_ACCOUNT,
            )
        self.assertEqual(ctx.exception.status_code, 403)

    # Escalation

    async def test_cannot_assign_a_role_with_more_permissions(self) -> None:
        """``high`` grants ``high_perm`` (and, by inheritance,
        ``low_perm``); the caller lacks ``high_perm``."""
        response = await self._patch_role(self.other, self.high)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn(self.high_perm, response.json()['detail'])
        response = await self._invite(self.new, self.high)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            await self.graph.match(models.User, {'email': self.new}), []
        )
        self.assertEqual(await self._role_in(self.other, self.a), self.role)

    async def test_cannot_change_or_remove_a_stronger_member(self) -> None:
        for response in (
            await self._patch_role(self.boss, self.role),
            await self.client.delete(
                f'/organizations/{self.a}/members/{self.boss}'
            ),
            await self._invite(self.boss, self.role),
        ):
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self._role_in(self.boss, self.a), self.high)

    async def test_cannot_change_own_membership(self) -> None:
        for response in (
            await self._patch_role(self.caller, self.role),
            await self.client.delete(
                f'/organizations/{self.a}/members/{self.caller}'
            ),
            await self._invite(self.caller, self.role),
        ):
            self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(await self._role_in(self.caller, self.a), self.role)

    async def test_platform_operator_skips_the_subset_rule(self) -> None:
        self.is_admin = True
        response = await self._patch_role(self.other, self.high)
        self.assertEqual(response.status_code, 204, response.text)
        response = await self._patch_role(self.boss, self.role)
        self.assertEqual(response.status_code, 204, response.text)

    # Invite

    async def _invite_with_mail(
        self,
        email: str,
        local_enabled: bool = True,
        reset: mock.AsyncMock | None = None,
    ) -> dict[str, mock.AsyncMock]:
        sent = {
            'reset': reset or mock.AsyncMock(),
            'welcome': mock.AsyncMock(),
            'notice': mock.AsyncMock(),
        }
        with (
            mock.patch.object(mailer, 'send_password_reset', sent['reset']),
            mock.patch.object(mailer, 'send_welcome_email', sent['welcome']),
            mock.patch.object(mailer, 'send_content_email', sent['notice']),
            mock.patch.object(
                local_auth,
                'get_config',
                mock.AsyncMock(return_value=mock.Mock(enabled=local_enabled)),
            ),
            mock.patch.object(
                settings,
                'get_server_config',
                return_value=mock.Mock(ui_url='https://imbi.test'),
            ),
        ):
            response = await self._invite(email, self.role)
        self.assertEqual(response.status_code, 202, response.text)
        self.assertEqual(response.json(), {'email': email})
        return sent

    async def test_invite_new_local_user(self) -> None:
        sent = await self._invite_with_mail(self.new)
        self.assertEqual(await self._role_in(self.new, self.a), self.role)
        users = await self.graph.match(models.User, {'email': self.new})
        self.assertIsNone(users[0].password_hash)
        self.assertFalse(users[0].is_admin)
        sent['reset'].assert_awaited_once()
        self.assertEqual(
            sent['reset'].await_args.kwargs['reset_url_base'],
            'https://imbi.test/reset-password',
        )
        sent['welcome'].assert_not_awaited()
        sent['notice'].assert_not_awaited()

    async def test_invite_new_sso_user(self) -> None:
        sent = await self._invite_with_mail(self.new, local_enabled=False)
        sent['reset'].assert_not_awaited()
        sent['welcome'].assert_awaited_once()
        self.assertEqual(
            sent['welcome'].await_args.kwargs['login_url'],
            'https://imbi.test/login',
        )

    async def test_invite_existing_user(self) -> None:
        """Same response as for a new user; the user gets a notice."""
        await self.graph.execute(
            'MATCH (u:User {{email: {email}}}) SET u.password_hash = "x"'
            ' RETURN 1 AS ok',
            {'email': self.stranger},
            ['ok'],
        )
        sent = await self._invite_with_mail(self.stranger)
        self.assertEqual(await self._role_in(self.stranger, self.a), self.role)
        sent['reset'].assert_not_awaited()
        sent['notice'].assert_awaited_once()
        kwargs = sent['notice'].await_args.kwargs
        self.assertEqual(kwargs['to_email'], self.stranger)
        self.assertEqual(kwargs['organization_id'], self.a)
        self.assertEqual(kwargs['template_name'], 'member_added')
        self.assertIn(self.a, kwargs['content'].subject)

    async def test_invite_existing_user_with_no_password(self) -> None:
        """An account with no password and no SSO identity (its setup
        email failed) gets the link to set a password again."""
        sent = await self._invite_with_mail(self.stranger)
        sent['reset'].assert_awaited_once()
        self.assertEqual(sent['reset'].await_args.kwargs['display_name'], 'X')
        sent['notice'].assert_not_awaited()

    async def test_invite_existing_sso_user_gets_no_password_link(
        self,
    ) -> None:
        """An account with an SSO identity and no password gets only
        the member notice: a local password would bypass its identity
        provider. Also when the identity has an empty subject."""
        unlink = (
            'MATCH (:User {{email: {email}}})-[:HAS_IDENTITY]->'
            '(c:IdentityConnection) DETACH DELETE c RETURN 1 AS ok'
        )
        self.addAsyncCleanup(
            self.graph.execute, unlink, {'email': self.stranger}, ['ok']
        )
        for subject in (f'sso-{self.stranger}', ''):
            with self.subTest(subject=subject):
                await self.graph.execute(
                    'MATCH (u:User {{email: {email}}})'
                    ' CREATE (u)-[:HAS_IDENTITY]->'
                    '(:IdentityConnection {{subject: {subject}}})'
                    ' RETURN 1 AS ok',
                    {'email': self.stranger, 'subject': subject},
                    ['ok'],
                )
                sent = await self._invite_with_mail(self.stranger)
                sent['reset'].assert_not_awaited()
                sent['welcome'].assert_not_awaited()
                sent['notice'].assert_awaited_once()
                await self.graph.execute(
                    unlink, {'email': self.stranger}, ['ok']
                )

    async def test_invite_survives_mail_failure(self) -> None:
        await self._invite_with_mail(
            self.new, reset=mock.AsyncMock(side_effect=OSError('smtp down'))
        )
        self.assertEqual(await self._role_in(self.new, self.a), self.role)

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
        self.assertEqual(emails, {self.caller, self.other, self.boss})

    async def test_organization_update_uses_role_in_org(self) -> None:
        # The caller gets organization:update from its role in org B
        # only. The real resolver must not let it update org A.
        upd = f'{self.role}-upd'
        await self.graph.execute(
            """
            MERGE (p:Permission {{name: 'organization:update'}})
            WITH p
            MATCH (c:User {{email: {caller}}}), (b:Organization {{slug: {b}}})
            CREATE (r:Role {{slug: {upd}, name: {upd}}})-[:GRANTS]->(p)
            CREATE (c)-[:MEMBER_OF {{role: {upd}}}]->(b)
            RETURN 1 AS ok
            """,
            {'caller': self.caller, 'b': self.b, 'upd': upd},
            ['ok'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (r:Role {{slug: {upd}}}) DETACH DELETE r RETURN 1 AS ok',
            {'upd': upd},
            ['ok'],
        )
        self.granted.add('organization:update')
        patch = [{'op': 'replace', 'path': '/name', 'value': 'x'}]
        with mock.patch.object(
            org_auth, 'org_permissions', _REAL_ORG_PERMISSIONS
        ):
            response = await self.client.patch(
                f'/organizations/{self.a}', json=patch
            )
            self.assertEqual(response.status_code, 403)
            response = await self.client.patch(
                f'/organizations/{self.b}', json=patch
            )
            self.assertEqual(response.status_code, 200, response.text)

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
