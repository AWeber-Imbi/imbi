"""HTTP API tests.

The auth dependency that is stubbed is ``get_current_user`` -- the one that
would need a real JWT and a real graph. ``require_permission`` itself runs for
real above it, so the per-route permission checks and the ownership rule are
exercised rather than mocked past.

Postgres and ClickHouse are live: these assert what a request actually did to
the store and to run history, which is the only way to catch a route that
returns 200 and changes nothing.
"""

import asyncio
import datetime
import types
import typing
import uuid
from unittest import mock

import fastapi
import httpx

import imbi.scheduler.app
from apps.scheduler.tests import helpers, test_engine, test_store
from imbi.common import clickhouse, graph
from imbi.common import models as common_models
from imbi.common import settings as common_settings
from imbi.common.auth import permissions
from imbi.scheduler import engine as engine_module
from imbi.scheduler import (
    lifespans,
    models,
    runs,
    settings,
    store,
    triggers,
)
from imbi.scheduler.endpoints import dependencies

ALL_PERMISSIONS = frozenset(
    {
        dependencies.READ,
        dependencies.CREATE,
        dependencies.WRITE,
        dependencies.DELETE,
        dependencies.RUN,
    }
)

OWNER = 'owner@example.com'
OTHER = 'other@example.com'

#: The organizations of the caller, unless a case sets others.
MEMBER_ORGS = {
    'acme': 'org-acme',
    'aweber': 'org-aweber',
    'other': 'org-other',
}


def task_body(**overrides: typing.Any) -> dict[str, typing.Any]:
    """Return a valid ``POST /tasks`` body."""
    body: dict[str, typing.Any] = {
        'slug': 'nightly-recompute',
        'name': 'Nightly recompute',
        'organization': 'acme',
        'trigger': {'kind': 'cron', 'expression': '0 6 * * *'},
        'identity': {'kind': 'service_account', 'subject': 'imbi-scheduler'},
        'target': {
            'kind': 'api',
            'method': 'POST',
            'path': '/scoring/recompute-all',
        },
    }
    body.update(overrides)
    return body


class EndpointTestCase(test_store.StoreTestCase):
    """Boots the app with the store, engine, and caller under our control."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.assertTrue(await clickhouse.initialize())
        await clickhouse.setup_schema()
        self.executor = test_engine.StubExecutor()
        self.engine = engine_module.Engine(
            self.tasks,
            typing.cast('typing.Any', self.executor),
            settings.Scheduler(),
        )
        self.app = imbi.scheduler.app.create_app()
        # The injectors, not the Annotated aliases: there is one of each, so an
        # override here reaches every route regardless of how it spells the
        # dependency.
        self.app.dependency_overrides[store._inject_tasks] = lambda: self.tasks
        self.app.dependency_overrides[lifespans._inject_engine] = (
            lambda: self.engine
        )
        self.as_user(OWNER, ALL_PERMISSIONS)
        self.in_scope(MEMBER_ORGS)
        # ASGITransport rather than TestClient: TestClient drives the app from
        # a worker thread with its own event loop, and the psycopg pool these
        # cases assert against belongs to this one. Nothing enters the app's
        # lifespan either -- that would bootstrap the graph and start the
        # trigger loop; the routes get their resources from the overrides.
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app),
            base_url='http://scheduler.test',
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        await clickhouse.aclose()
        await super().asyncTearDown()

    def as_user(
        self, email: str, granted: typing.Iterable[str], *, admin: bool = False
    ) -> None:
        """Authenticate every subsequent request as this principal."""
        context = permissions.AuthContext(
            user=common_models.User(
                email=email, display_name=email, is_admin=admin
            ),
            auth_method='jwt',
            permissions=set(granted),
        )
        self.app.dependency_overrides[permissions.get_current_user] = (
            lambda: context
        )

    def as_service_account(
        self, slug: str, granted: typing.Iterable[str]
    ) -> None:
        """Authenticate as a service account, which has no ``user``."""
        context = permissions.AuthContext(
            service_account=common_models.ServiceAccount(
                slug=slug, display_name=slug
            ),
            auth_method='client_credentials',
            permissions=set(granted),
        )
        self.app.dependency_overrides[permissions.get_current_user] = (
            lambda: context
        )

    def in_scope(
        self,
        organizations: dict[str, str],
        *,
        everything: bool = False,
        grants: dict[str, set[str]] | None = None,
    ) -> None:
        """Make every subsequent request see these organizations.

        Without `grants`, the caller has all of their permissions in each
        organization.
        """

        def scope(
            auth: typing.Annotated[
                permissions.AuthContext,
                fastapi.Depends(permissions.get_current_user),
            ],
        ) -> dependencies.Scope:
            return dependencies.Scope(
                auth,
                dict(organizations),
                everything,
                grants={
                    org_id: set(auth.permissions)
                    for org_id in organizations.values()
                }
                if grants is None
                else grants,
            )

        self.app.dependency_overrides[dependencies.scope] = scope

    async def given_task(self, **overrides: typing.Any) -> models.Task:
        """Store a task owned by ``OWNER``, in ``acme`` by default."""
        overrides.setdefault('created_by', OWNER)
        overrides.setdefault('kind', 'user')
        overrides.setdefault('organization', 'acme')
        overrides.setdefault(
            'organization_id', MEMBER_ORGS.get(overrides['organization'])
        )
        return await self.tasks.create(helpers.build_task(**overrides))


class PermissionTests(EndpointTestCase):
    """Every route enforces the permission the PRD assigns it."""

    async def test_each_route_requires_its_permission(self) -> None:
        task = await self.given_task()
        run = runs.start(task, datetime.datetime.now(datetime.UTC))
        await runs.record(run)
        cases: list[tuple[str, str, str, dict[str, typing.Any]]] = [
            ('GET', '/api/tasks', dependencies.READ, {}),
            (
                'POST',
                '/api/tasks',
                dependencies.CREATE,
                {'json': task_body(slug='another')},
            ),
            ('GET', f'/api/tasks/{task.slug}', dependencies.READ, {}),
            (
                'PATCH',
                f'/api/tasks/{task.slug}',
                dependencies.WRITE,
                {'json': [{'op': 'replace', 'path': '/name', 'value': 'x'}]},
            ),
            ('POST', f'/api/tasks/{task.slug}/pause', dependencies.WRITE, {}),
            ('POST', f'/api/tasks/{task.slug}/resume', dependencies.WRITE, {}),
            ('POST', f'/api/tasks/{task.slug}/run', dependencies.RUN, {}),
            ('POST', f'/api/tasks/{task.slug}/dry-run', dependencies.READ, {}),
            ('GET', f'/api/tasks/{task.slug}/runs', dependencies.READ, {}),
            ('GET', f'/api/runs/{run.run_id}', dependencies.READ, {}),
            ('POST', f'/api/runs/{run.run_id}/cancel', dependencies.RUN, {}),
            # Last on purpose: it removes the task every case above addresses,
            # and from here they would 404 rather than reach their handler.
            ('DELETE', f'/api/tasks/{task.slug}', dependencies.DELETE, {}),
        ]
        for method, path, needed, kwargs in cases:
            with self.subTest(route=f'{method} {path}', permission=needed):
                self.as_user(OWNER, ALL_PERMISSIONS - {needed})
                denied = await self.client.request(method, path, **kwargs)
                self.assertEqual(403, denied.status_code)
                self.as_user(OWNER, {needed})
                allowed = await self.client.request(method, path, **kwargs)
                self.assertNotEqual(403, allowed.status_code)
                # Not just "not 403": a 404 would satisfy that while proving
                # only that the route exists, never that the granted
                # permission carried the request into the handler.
                self.assertNotEqual(404, allowed.status_code)

    async def test_an_admin_user_bypasses_the_permission_check(self) -> None:
        await self.given_task()
        self.as_user(OWNER, set(), admin=True)
        self.assertEqual(
            200, (await self.client.get('/api/tasks')).status_code
        )

    async def test_a_service_account_never_bypasses(self) -> None:
        # `is_admin` reads False for a service account by construction, so a
        # machine principal needs the permission granted explicitly.
        self.as_service_account('imbi-scheduler', set())
        self.assertEqual(
            403, (await self.client.get('/api/tasks')).status_code
        )


class OwnershipTests(EndpointTestCase):
    """A caller manages their own tasks; anything else needs admin."""

    async def test_another_principals_task_cannot_be_managed(self) -> None:
        task = await self.given_task(created_by=OTHER)
        self.as_user(OWNER, ALL_PERMISSIONS)
        response = await self.client.post(f'/api/tasks/{task.slug}/pause')
        self.assertEqual(403, response.status_code)
        self.assertIn(OTHER, response.json()['detail'])

    async def test_scheduled_task_admin_manages_anyones_task(self) -> None:
        task = await self.given_task(created_by=OTHER)
        self.as_user(OWNER, {dependencies.WRITE, dependencies.ADMIN})
        response = await self.client.post(f'/api/tasks/{task.slug}/pause')
        self.assertEqual(200, response.status_code)
        self.assertFalse(response.json()['enabled'])

    async def test_a_system_task_needs_admin_even_from_its_creator(
        self,
    ) -> None:
        # The scheduler's own service account creates the platform's system
        # tasks, so ownership alone would hand every one of them to whoever
        # holds that account.
        task = await self.given_task(kind='system', created_by=OWNER)
        self.as_user(OWNER, ALL_PERMISSIONS)
        response = await self.client.delete(f'/api/tasks/{task.slug}')
        self.assertEqual(403, response.status_code)
        self.assertIn('system tasks', response.json()['detail'])

    async def test_reading_is_not_restricted_by_ownership(self) -> None:
        task = await self.given_task(created_by=OTHER)
        self.as_user(OWNER, {dependencies.READ})
        self.assertEqual(
            200, (await self.client.get(f'/api/tasks/{task.slug}')).status_code
        )

    async def test_a_missing_task_is_404_not_403(self) -> None:
        self.as_user(OWNER, ALL_PERMISSIONS)
        self.assertEqual(
            404, (await self.client.post('/api/tasks/nope/pause')).status_code
        )

    async def test_creating_a_system_task_needs_admin(self) -> None:
        self.as_user(OWNER, {dependencies.CREATE})
        refused = await self.client.post(
            '/api/tasks', json=task_body(kind='system')
        )
        self.assertEqual(403, refused.status_code)
        self.as_user(OWNER, {dependencies.CREATE, dependencies.ADMIN})
        created = await self.client.post(
            '/api/tasks', json=task_body(kind='system')
        )
        self.assertEqual(201, created.status_code)


class CreateTests(EndpointTestCase):
    async def test_a_duplicate_slug_is_a_conflict_not_a_crash(self) -> None:
        # `tasks_slug_key` is a unique index, and the resulting
        # `UniqueViolation` reached the handler unhandled -- a 500 for a
        # request whose only fault is that the slug is taken.
        first = await self.client.post('/api/tasks', json=task_body())
        self.assertEqual(201, first.status_code)
        second = await self.client.post('/api/tasks', json=task_body())
        self.assertEqual(409, second.status_code)
        self.assertIn('already exists', second.json()['detail'])

    async def test_the_server_owns_the_derived_fields(self) -> None:
        response = await self.client.post('/api/tasks', json=task_body())
        self.assertEqual(201, response.status_code)
        body = response.json()
        # created_by is the authenticated caller, never a claim in the body.
        self.assertEqual(OWNER, body['created_by'])
        self.assertEqual(OWNER, body['updated_by'])
        self.assertIsNotNone(body['next_run_at'])
        self.assertEqual(0, body['consecutive_skips'])
        stored = await self.tasks.get('nightly-recompute')
        assert stored is not None
        self.assertEqual(OWNER, stored.created_by)

    async def test_a_created_task_is_scheduled_immediately(self) -> None:
        # Without this the task would sit with a null next_run_at until
        # something else rescheduled it, which nothing does.
        response = await self.client.post(
            '/api/tasks',
            json=task_body(trigger={'kind': 'interval', 'hours': 1}),
        )
        due = datetime.datetime.fromisoformat(response.json()['next_run_at'])
        self.assertGreater(due, datetime.datetime.now(datetime.UTC))

    async def test_a_disabled_task_is_not_scheduled(self) -> None:
        response = await self.client.post(
            '/api/tasks', json=task_body(enabled=False)
        )
        self.assertIsNone(response.json()['next_run_at'])

    async def test_a_foreign_service_account_is_422(self) -> None:
        # W6's obligation: store.UnresolvableIdentity is a well-formed request
        # naming a principal this scheduler could never run as.
        response = await self.client.post(
            '/api/tasks',
            json=task_body(
                identity={
                    'kind': 'service_account',
                    'subject': 'someone-elses-sa',
                }
            ),
        )
        self.assertEqual(422, response.status_code)
        self.assertIn('ADR 0002', response.json()['detail'])

    async def test_a_template_the_sandbox_refuses_is_422(self) -> None:
        # A save-time check, so the task does not fail at each firing.
        target = {
            'kind': 'api',
            'method': 'POST',
            'path': '/scoring/recompute-all',
            'body': {'x': '{{ 1 | no_such_filter }}'},
        }
        response = await self.client.post(
            '/api/tasks', json=task_body(target=target)
        )
        self.assertEqual(422, response.status_code)
        self.assertIn('no_such_filter', response.json()['detail'])
        created = await self.client.post('/api/tasks', json=task_body())
        self.assertEqual(201, created.status_code)
        response = await self.client.patch(
            '/api/tasks/nightly-recompute',
            json=[{'op': 'replace', 'path': '/target', 'value': target}],
        )
        self.assertEqual(422, response.status_code)

    async def test_an_unknown_field_is_refused(self) -> None:
        response = await self.client.post(
            '/api/tasks', json=task_body(next_run_at='2026-01-01T00:00:00Z')
        )
        self.assertEqual(422, response.status_code)

    async def test_an_api_target_without_an_identity_is_422(self) -> None:
        body = task_body()
        del body['identity']
        self.assertEqual(
            422, (await self.client.post('/api/tasks', json=body)).status_code
        )


class PatchTests(EndpointTestCase):
    async def test_patching_kind_to_system_needs_admin(self) -> None:
        # Escalation by patch. `load_for_management` authorizes the caller for
        # the task as it stands, which says nothing about what they are turning
        # it into, so an owner holding only `write` could otherwise promote
        # their own `user` task to `system` and acquire one that creation
        # (`test_creating_a_system_task_needs_admin`) would have refused them.
        task = await self.given_task()
        self.as_user(OWNER, {dependencies.WRITE})
        promote = [{'op': 'replace', 'path': '/kind', 'value': 'system'}]
        refused = await self.client.patch(
            f'/api/tasks/{task.slug}', json=promote
        )
        self.assertEqual(403, refused.status_code)
        unchanged = await self.tasks.get(task.slug)
        self.assertIsNotNone(unchanged)
        self.assertEqual('user', unchanged.kind)
        # Still permitted for an admin: the field is guarded, not frozen.
        self.as_user(OWNER, {dependencies.WRITE, dependencies.ADMIN})
        allowed = await self.client.patch(
            f'/api/tasks/{task.slug}', json=promote
        )
        self.assertEqual(200, allowed.status_code)
        self.assertEqual('system', allowed.json()['kind'])

    async def test_a_trigger_change_recomputes_the_next_firing(self) -> None:
        task = await self.given_task(
            trigger=triggers.CronTrigger(expression='0 6 * * *'),
            next_run_at=test_store.utc(2030, 1, 1, 6),
        )
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[
                {
                    'op': 'replace',
                    'path': '/trigger',
                    'value': {'kind': 'interval', 'minutes': 5},
                }
            ],
        )
        self.assertEqual(200, response.status_code)
        due = datetime.datetime.fromisoformat(response.json()['next_run_at'])
        # The old 2030 time would otherwise stand, so the change would look
        # accepted and then be ignored for years.
        self.assertLess(
            due,
            datetime.datetime.now(datetime.UTC)
            + datetime.timedelta(minutes=6),
        )

    async def test_a_timezone_change_recomputes_the_next_firing(self) -> None:
        task = await self.given_task(next_run_at=test_store.utc(2030, 1, 1, 6))
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[
                {
                    'op': 'replace',
                    'path': '/timezone',
                    'value': 'America/New_York',
                }
            ],
        )
        self.assertEqual(200, response.status_code)
        self.assertNotEqual(
            test_store.utc(2030, 1, 1, 6),
            datetime.datetime.fromisoformat(response.json()['next_run_at']),
        )

    async def test_an_unrelated_change_leaves_the_schedule_alone(self) -> None:
        when = test_store.utc(2030, 1, 1, 6)
        task = await self.given_task(next_run_at=when)
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[{'op': 'replace', 'path': '/name', 'value': 'Renamed'}],
        )
        self.assertEqual('Renamed', response.json()['name'])
        self.assertEqual(
            when,
            datetime.datetime.fromisoformat(response.json()['next_run_at']),
        )

    async def _patch(
        self, task: models.Task, path: str, value: object
    ) -> httpx.Response:
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[{'op': 'replace', 'path': path, 'value': value}],
        )
        self.assertEqual(200, response.status_code, response.text)
        return response

    async def _accountable(self, task: models.Task) -> str:
        stored = await self.tasks.get(task.slug)
        assert stored is not None
        return stored.accountable

    async def test_a_pause_or_a_pure_disable_does_not_move_it(self) -> None:
        """A person who only stops a task does not answer for its runs.

        The executor sends ``accountable`` to imbi-api, which makes that
        person the owner of the agent tasks the task makes (ADR 0020).
        """
        task = await self.given_task(created_by=OTHER)
        self.as_user(OWNER, ALL_PERMISSIONS, admin=True)
        response = await self.client.post(f'/api/tasks/{task.slug}/pause')
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(OTHER, await self._accountable(task))
        disabled = await self.given_task(slug='acct-disable', created_by=OTHER)
        await self._patch(disabled, '/enabled', False)
        self.assertEqual(OTHER, await self._accountable(disabled))

    async def test_every_other_patch_moves_it(self) -> None:
        """Deny by default: the render context exposes every field."""
        for path, value in (
            ('/target/path', '/agent-tasks/'),
            ('/name', 'Renamed'),
            ('/tags', ['nightly']),
            ('/execution/retries', 2),
            ('/kind', 'user'),
            ('/enabled', True),
        ):
            with self.subTest(path=path):
                kind = 'system' if path == '/kind' else 'user'
                task = await self.given_task(
                    slug=f'acct{path.replace("/", "-")}',
                    created_by=OTHER,
                    kind=kind,
                    enabled=path != '/enabled',
                )
                self.as_user(OWNER, ALL_PERMISSIONS, admin=True)
                response = await self._patch(task, path, value)
                self.assertEqual(OWNER, response.json()['updated_by'])
                self.assertEqual(OWNER, await self._accountable(task))
                stored = await self.tasks.get(task.slug)
                assert stored is not None
                self.assertEqual(OTHER, stored.created_by)

    async def test_a_disable_with_another_change_moves_it(self) -> None:
        task = await self.given_task(created_by=OTHER)
        self.as_user(OWNER, ALL_PERMISSIONS, admin=True)
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[
                {'op': 'replace', 'path': '/enabled', 'value': False},
                {'op': 'replace', 'path': '/name', 'value': 'Renamed'},
            ],
        )
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(OWNER, await self._accountable(task))

    async def test_a_resume_moves_it_back(self) -> None:
        task = await self.given_task(created_by=OTHER)
        self.as_user(OWNER, ALL_PERMISSIONS, admin=True)
        await self._patch(task, '/target/path', '/agent-tasks/')
        response = await self.client.post(f'/api/tasks/{task.slug}/pause')
        self.assertEqual(OWNER, await self._accountable(task))
        self.as_user(OTHER, ALL_PERMISSIONS, admin=True)
        response = await self.client.post(f'/api/tasks/{task.slug}/resume')
        self.assertEqual(200, response.status_code, response.text)
        self.assertEqual(OTHER, await self._accountable(task))

    async def test_a_run_now_is_the_firers_for_that_run_only(self) -> None:
        """The run sends the firer; the next scheduled run does not."""
        due = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
            seconds=1
        )
        task = await self.given_task(created_by=OTHER, next_run_at=due)
        self.as_user(OWNER, ALL_PERMISSIONS, admin=True)
        await self._patch(task, '/target/path', '/agent-tasks/')
        self.as_user(OTHER, ALL_PERMISSIONS, admin=True)
        response = await self.client.post(f'/api/tasks/{task.slug}/run')
        self.assertIn(response.status_code, (200, 201), response.text)
        self.assertEqual(OWNER, await self._accountable(task))
        await self.engine.tick(datetime.datetime.now(datetime.UTC))
        self.assertEqual([task.slug] * 2, self.executor.fired)
        self.assertEqual([OTHER, OWNER], self.executor.accountable)

    async def test_a_server_owned_field_cannot_be_patched(self) -> None:
        task = await self.given_task()
        for path in (
            '/id',
            '/created_by',
            '/updated_by',
            '/created_at',
            '/next_run_at',
        ):
            with self.subTest(path=path):
                response = await self.client.patch(
                    f'/api/tasks/{task.slug}',
                    json=[{'op': 'replace', 'path': path, 'value': 'x'}],
                )
                self.assertEqual(400, response.status_code)
                self.assertIn('read-only', response.json()['detail'])

    async def test_the_slug_cannot_be_patched(self) -> None:
        task = await self.given_task()
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[{'op': 'replace', 'path': '/slug', 'value': 'renamed'}],
        )
        self.assertEqual(400, response.status_code)

    async def test_a_patch_into_an_invalid_task_is_422(self) -> None:
        task = await self.given_task()
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[
                {'op': 'replace', 'path': '/timezone', 'value': 'Mars/Olympus'}
            ],
        )
        self.assertEqual(422, response.status_code)

    async def test_a_patch_to_a_foreign_service_account_is_422(self) -> None:
        # The same predicate creation uses, so a patch cannot reach a state
        # POST would have refused.
        task = await self.given_task()
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[
                {
                    'op': 'replace',
                    'path': '/identity/subject',
                    'value': 'someone-elses-sa',
                }
            ],
        )
        self.assertEqual(422, response.status_code)
        self.assertIn('ADR 0002', response.json()['detail'])

    async def test_a_failed_test_operation_is_422(self) -> None:
        task = await self.given_task()
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[{'op': 'test', 'path': '/name', 'value': 'wrong'}],
        )
        self.assertEqual(422, response.status_code)


class LifecycleTests(EndpointTestCase):
    async def test_pause_disables_without_deleting(self) -> None:
        task = await self.given_task()
        response = await self.client.post(f'/api/tasks/{task.slug}/pause')
        self.assertFalse(response.json()['enabled'])
        self.assertIsNotNone(await self.tasks.get(task.slug))

    async def test_resume_reschedules_from_now(self) -> None:
        task = await self.given_task(
            enabled=False, next_run_at=test_store.utc(2020, 1, 1)
        )
        response = await self.client.post(f'/api/tasks/{task.slug}/resume')
        self.assertTrue(response.json()['enabled'])
        due = datetime.datetime.fromisoformat(response.json()['next_run_at'])
        # A stale past time would read as a misfire on the first tick, making
        # a resumed task indistinguishable from one that never recovered.
        self.assertGreater(due, datetime.datetime.now(datetime.UTC))

    async def test_delete_removes_the_task(self) -> None:
        task = await self.given_task()
        self.assertEqual(
            204,
            (await self.client.delete(f'/api/tasks/{task.slug}')).status_code,
        )
        self.assertIsNone(await self.tasks.get(task.slug))

    async def test_listing_filters(self) -> None:
        await self.given_task(slug='alpha', organization='aweber')
        await self.given_task(slug='beta', organization='other')
        await self.given_task(slug='gamma', enabled=False)
        cases: list[tuple[dict[str, str], list[str]]] = [
            ({'organization': 'aweber'}, ['alpha']),
            ({'enabled': 'false'}, ['gamma']),
            ({'kind': 'user'}, ['alpha', 'beta', 'gamma']),
        ]
        for params, expected in cases:
            with self.subTest(params=params):
                response = await self.client.get('/api/tasks', params=params)
                self.assertEqual(
                    expected, [row['slug'] for row in response.json()]
                )


class RunNowTests(EndpointTestCase):
    async def test_running_a_task_records_a_run(self) -> None:
        task = await self.given_task()
        response = await self.client.post(f'/api/tasks/{task.slug}/run')
        self.assertEqual(200, response.status_code)
        self.assertEqual('succeeded', response.json()['state'])
        self.assertEqual([task.slug], self.executor.fired)
        self.assertEqual(1, len(await runs.for_task(task.id)))

    async def test_a_paused_scheduler_refuses_to_run(self) -> None:
        task = await self.given_task()
        with mock.patch.object(
            self.tasks, 'paused', mock.AsyncMock(return_value=True)
        ):
            response = await self.client.post(f'/api/tasks/{task.slug}/run')
        self.assertEqual(409, response.status_code)
        self.assertEqual([], self.executor.fired)

    async def test_a_disabled_task_still_runs_on_demand(self) -> None:
        # Disabling stops the schedule; firing by hand is usually how an
        # operator decides whether it is safe to re-enable.
        task = await self.given_task(enabled=False)
        response = await self.client.post(f'/api/tasks/{task.slug}/run')
        self.assertEqual(200, response.status_code)
        self.assertEqual([task.slug], self.executor.fired)

    async def test_an_on_demand_run_respects_the_instance_limit(self) -> None:
        task = await self.given_task()
        held = await self.tasks.acquire_lease(
            task.id,
            run_id=uuid.uuid4(),
            limit=1,
            ttl=datetime.timedelta(minutes=1),
        )
        self.assertIsNotNone(held)
        response = await self.client.post(f'/api/tasks/{task.slug}/run')
        self.assertEqual('skipped', response.json()['state'])
        self.assertEqual([], self.executor.fired)

    async def test_an_on_demand_run_ignores_misfire_grace(self) -> None:
        # A manual run is on time by definition; the stale next_run_at that
        # would misfire a scheduled firing must not block it.
        task = await self.given_task(
            next_run_at=test_store.utc(2020, 1, 1),
            execution=models.ExecutionPolicy(misfire_grace_time=1),
        )
        response = await self.client.post(f'/api/tasks/{task.slug}/run')
        self.assertEqual('succeeded', response.json()['state'])


class DryRunTests(EndpointTestCase):
    async def test_a_dry_run_makes_no_call_and_records_nothing(self) -> None:
        task = await self.given_task()
        response = await self.client.post(f'/api/tasks/{task.slug}/dry-run')
        self.assertEqual(200, response.status_code)
        self.assertTrue(response.json()['would_run'])
        self.assertEqual([], self.executor.fired)
        # A dry run in history would corrupt the outcome counters.
        self.assertEqual([], await runs.for_task(task.id))

    async def test_a_dry_run_needs_only_read(self) -> None:
        task = await self.given_task()
        self.as_user(OWNER, {dependencies.READ})
        self.assertEqual(
            200,
            (
                await self.client.post(f'/api/tasks/{task.slug}/dry-run')
            ).status_code,
        )

    async def test_a_dry_run_is_not_restricted_by_ownership(self) -> None:
        task = await self.given_task(created_by=OTHER)
        self.as_user(OWNER, {dependencies.READ})
        self.assertEqual(
            200,
            (
                await self.client.post(f'/api/tasks/{task.slug}/dry-run')
            ).status_code,
        )


class HistoryTests(EndpointTestCase):
    async def test_a_run_is_readable_by_id(self) -> None:
        task = await self.given_task()
        run = runs.start(task, datetime.datetime.now(datetime.UTC))
        await runs.record(run)
        response = await self.client.get(f'/api/runs/{run.run_id}')
        self.assertEqual(200, response.status_code)
        self.assertEqual(run.run_id, response.json()['run_id'])

    async def test_an_unknown_run_is_404(self) -> None:
        self.assertEqual(
            404,
            (await self.client.get(f'/api/runs/{uuid.uuid4()}')).status_code,
        )

    async def test_history_pages(self) -> None:
        task = await self.given_task()
        for index in range(3):
            await runs.record(
                runs.start(
                    task,
                    datetime.datetime.now(datetime.UTC)
                    + datetime.timedelta(seconds=index),
                )
            )
        first = await self.client.get(
            f'/api/tasks/{task.slug}/runs', params={'limit': 2}
        )
        self.assertEqual(2, len(first.json()))
        rest = await self.client.get(
            f'/api/tasks/{task.slug}/runs', params={'limit': 2, 'offset': 2}
        )
        self.assertEqual(1, len(rest.json()))

    async def test_an_out_of_range_limit_is_refused(self) -> None:
        task = await self.given_task()
        self.assertEqual(
            422,
            (
                await self.client.get(
                    f'/api/tasks/{task.slug}/runs', params={'limit': 10_000}
                )
            ).status_code,
        )

    async def test_history_for_an_unknown_task_is_404(self) -> None:
        self.assertEqual(
            404, (await self.client.get('/api/tasks/nope/runs')).status_code
        )

    async def _anothers_run(self) -> tuple[models.Task, runs.Run]:
        """Record a run for a task owned by ``OTHER``, viewed as ``OWNER``."""
        task = await self.given_task(created_by=OTHER)
        run = runs.start(task, datetime.datetime.now(datetime.UTC))
        await runs.record(run)
        self.as_user(OWNER, ALL_PERMISSIONS)
        return task, run

    async def test_another_owners_history_is_refused(self) -> None:
        # `response_excerpt` carries part of the target's reply, so run
        # history is ownership-scoped even though the definition is not.
        task, _ = await self._anothers_run()
        response = await self.client.get(f'/api/tasks/{task.slug}/runs')
        self.assertEqual(403, response.status_code)

    async def test_another_owners_run_is_refused_by_id(self) -> None:
        # The by-id route must not be a way around the listing route.
        _, run = await self._anothers_run()
        response = await self.client.get(f'/api/runs/{run.run_id}')
        self.assertEqual(403, response.status_code)

    async def test_an_admin_reads_another_owners_runs(self) -> None:
        task, run = await self._anothers_run()
        self.as_user(OWNER, ALL_PERMISSIONS, admin=True)
        self.assertEqual(
            200, (await self.client.get(f'/api/runs/{run.run_id}')).status_code
        )
        self.assertEqual(
            200,
            (
                await self.client.get(f'/api/tasks/{task.slug}/runs')
            ).status_code,
        )

    async def test_a_run_whose_task_is_gone_needs_admin(self) -> None:
        # No owner left to authorize against. Unlike `cancel_run`, which
        # allows this so a job is never left unstoppable, a read has no such
        # necessity -- so it is admin-only rather than open.
        task = await self.given_task(created_by=OTHER)
        run = runs.start(task, datetime.datetime.now(datetime.UTC))
        await runs.record(run)
        self.assertTrue(await self.tasks.delete(task.slug))
        self.as_user(OWNER, ALL_PERMISSIONS)
        self.assertEqual(
            404, (await self.client.get(f'/api/runs/{run.run_id}')).status_code
        )
        self.as_user(OWNER, ALL_PERMISSIONS, admin=True)
        self.assertEqual(
            200, (await self.client.get(f'/api/runs/{run.run_id}')).status_code
        )


class CancelEndpointTests(EndpointTestCase):
    async def _in_flight(self, **overrides: typing.Any) -> runs.Run:
        """Record a running run for a task and give it an execution lease."""
        task = await self.given_task(**overrides)
        run = runs.start(
            task, datetime.datetime.now(datetime.UTC), run_id=uuid.uuid4()
        )
        await runs.record(run)
        lease = await self.tasks.acquire_lease(
            task.id,
            run_id=uuid.UUID(run.run_id),
            limit=1,
            ttl=datetime.timedelta(minutes=1),
        )
        assert lease is not None
        return run

    async def test_cancelling_an_in_flight_run_is_accepted(self) -> None:
        run = await self._in_flight()
        response = await self.client.post(f'/api/runs/{run.run_id}/cancel')
        self.assertEqual(200, response.status_code)
        self.assertTrue(response.json()['requested'])
        self.assertTrue(
            await self.tasks.cancel_requested(uuid.UUID(run.run_id))
        )

    async def test_cancelling_a_finished_run_is_409(self) -> None:
        task = await self.given_task()
        run = runs.finish(
            runs.start(task, datetime.datetime.now(datetime.UTC)),
            'succeeded',
            runs.Outcome(http_status=200),
        )
        await runs.record(run)
        response = await self.client.post(f'/api/runs/{run.run_id}/cancel')
        self.assertEqual(409, response.status_code)
        self.assertIn('already finished', response.json()['detail'])

    async def test_cancelling_a_run_with_no_lease_is_409(self) -> None:
        # Recorded as running but its lease is gone: the replica died, or it
        # finished between the history read and now.
        task = await self.given_task()
        run = runs.start(task, datetime.datetime.now(datetime.UTC))
        await runs.record(run)
        response = await self.client.post(f'/api/runs/{run.run_id}/cancel')
        self.assertEqual(409, response.status_code)
        self.assertIn('not in flight', response.json()['detail'])

    async def test_cancelling_an_unknown_run_is_404(self) -> None:
        self.assertEqual(
            404,
            (
                await self.client.post(f'/api/runs/{uuid.uuid4()}/cancel')
            ).status_code,
        )

    async def test_a_non_canonical_run_id_never_reaches_the_cancel(
        self,
    ) -> None:
        """Why `Engine.cancel` needs no UUID normalization.

        Postgres matches any textual UUID spelling in the leases table, so a
        broadcast keyed on a non-canonical id would flag the lease while
        `_cancel_local` failed to find it in `_in_flight`, which is keyed by
        `str(uuid4())`. That is unreachable: run history is a ClickHouse
        ``String`` compared byte-for-byte, so the lookup 404s before a cancel
        is ever requested. If this test fails, `Engine.cancel` needs to
        canonicalize.
        """
        run = await self._in_flight()
        response = await self.client.post(
            f'/api/runs/{run.run_id.upper()}/cancel'
        )
        self.assertEqual(404, response.status_code)
        self.assertFalse(
            await self.tasks.cancel_requested(uuid.UUID(run.run_id))
        )

    async def test_cancelling_anothers_run_needs_admin(self) -> None:
        run = await self._in_flight(created_by=OTHER)
        self.as_user(OWNER, {dependencies.RUN})
        self.assertEqual(
            403,
            (
                await self.client.post(f'/api/runs/{run.run_id}/cancel')
            ).status_code,
        )
        self.as_user(OWNER, {dependencies.RUN, dependencies.ADMIN})
        self.assertEqual(
            200,
            (
                await self.client.post(f'/api/runs/{run.run_id}/cancel')
            ).status_code,
        )


class CancelEnforcementTests(test_engine.EngineTestCase):
    """Cancellation has to interrupt the call, not just record the ask."""

    async def test_the_owning_replica_interrupts_the_run(self) -> None:
        # A long-running firing, cancelled mid-flight: the run must come back
        # `cancelled` rather than sitting out its timeout.
        self.executor.delay = 30
        task = await self.tasks.create(helpers.build_task())
        async with self.engine.listening():
            firing = asyncio.create_task(self.engine.run_now(task))
            # The call, not just the lease: the lease is taken first, and a
            # cancel in between ends the run before the request is sent.
            await self._wait_for_slot(task.slug)
            run_id = await self._lease_run_id(task.id)
            self.assertTrue(await self.engine.cancel(str(run_id)))
            run = await asyncio.wait_for(firing, timeout=10)
        self.assertEqual('cancelled', run.state)
        self.assertIn('may have already acted', run.error_message)

    async def test_a_cancel_before_the_call_says_nothing_happened(
        self,
    ) -> None:
        # Flagged between taking the lease and starting, so the NOTIFY had
        # nothing in `_in_flight` to cancel. The message must not imply the
        # target was reached.
        task = await self.tasks.create(helpers.build_task())
        run_id = uuid.uuid4()
        await self.tasks.acquire_lease(
            task.id,
            run_id=run_id,
            limit=5,
            ttl=datetime.timedelta(minutes=1),
        )
        await self.tasks.request_cancel(str(run_id))
        run = await self.engine._execute(
            task, datetime.datetime.now(datetime.UTC), run_id
        )
        self.assertEqual('cancelled', run.state)
        self.assertIn('before the request was sent', run.error_message)
        self.assertEqual([], self.executor.fired)

    async def test_a_cancel_during_the_flag_check_is_honoured(self) -> None:
        # The NOTIFY can arrive while the flag check is still in flight: the
        # check read the flag before the cancel committed, and the run is not
        # yet in `_in_flight`. The cancel must not be lost, or the run fires
        # anyway.
        task = await self.tasks.create(helpers.build_task())
        run_id = uuid.uuid4()
        await self.tasks.acquire_lease(
            task.id,
            run_id=run_id,
            limit=5,
            ttl=datetime.timedelta(minutes=1),
        )
        checks = 0

        async def cancel_requested(_run_id: uuid.UUID) -> bool:
            nonlocal checks
            checks += 1
            if checks == 1:
                self.engine._cancel_local(str(run_id))
            return False

        with mock.patch.object(
            self.tasks, 'cancel_requested', cancel_requested
        ):
            run = await self.engine._execute(
                task, datetime.datetime.now(datetime.UTC), run_id
            )
        self.assertEqual('cancelled', run.state)
        self.assertIn('before the request was sent', run.error_message)
        self.assertEqual([], self.executor.fired)

    async def test_a_cancel_sent_on_entering_listening_is_enforced(
        self,
    ) -> None:
        # `listening()` must not return before its `LISTEN` is open: a NOTIFY
        # sent before then is lost, and the run sits out its timeout.
        connect = engine_module.psycopg.AsyncConnection.connect

        async def slow_connect(*args: typing.Any, **kwargs: typing.Any):
            await asyncio.sleep(0.5)
            return await connect(*args, **kwargs)

        self.executor.delay = 30
        task = await self.tasks.create(helpers.build_task())
        firing = asyncio.create_task(self.engine.run_now(task))
        await self._wait_for_slot(task.slug)
        with mock.patch.object(
            engine_module.psycopg.AsyncConnection, 'connect', slow_connect
        ):
            async with self.engine.listening():
                await self.engine.cancel(
                    str(await self._lease_run_id(task.id))
                )
                run = await asyncio.wait_for(firing, timeout=10)
        self.assertEqual('cancelled', run.state)

    async def test_a_cancel_while_the_listener_reconnects_is_enforced(
        self,
    ) -> None:
        # A NOTIFY sent while the `LISTEN` connection is down is lost. Once
        # the listener is back, the flag must be read again, or the run sits
        # out its timeout.
        connect = engine_module.psycopg.AsyncConnection.connect
        conns: list[typing.Any] = []
        up = asyncio.Event()
        up.set()
        both_down = asyncio.Event()
        waiting = 0

        async def gated_connect(*args: typing.Any, **kwargs: typing.Any):
            nonlocal waiting
            if not up.is_set():
                waiting += 1
                if waiting == 2:
                    both_down.set()
                await up.wait()
            conn = await connect(*args, **kwargs)
            conns.append(conn)
            return conn

        self.executor.delay = 30
        task = await self.tasks.create(helpers.build_task())
        with (
            mock.patch.object(engine_module, 'LISTEN_RETRY_MIN_DELAY', 0.01),
            # Only the engine's listeners: the store pool connects through
            # the real `psycopg`, so it can neither take nor count a slot.
            mock.patch.object(
                engine_module,
                'psycopg',
                types.SimpleNamespace(
                    AsyncConnection=types.SimpleNamespace(
                        connect=gated_connect
                    )
                ),
            ),
        ):
            async with self.engine.listening():
                firing = asyncio.create_task(self.engine.run_now(task))
                await self._wait_for_slot(task.slug)
                run_id = await self._lease_run_id(task.id)
                up.clear()
                async with await connect(
                    common_settings.Postgres().session_url, autocommit=True
                ) as admin:
                    for conn in conns:
                        await admin.execute(
                            'SELECT pg_terminate_backend(%s)',
                            (conn.info.backend_pid,),
                        )
                # Both listeners have seen the drop and wait to reconnect, so
                # the NOTIFY below reaches no one.
                await asyncio.wait_for(both_down.wait(), timeout=5)
                self.assertTrue(await self.engine.cancel(str(run_id)))
                up.set()
                run = await asyncio.wait_for(firing, timeout=10)
        self.assertEqual('cancelled', run.state)
        self.assertIn('may have already acted', run.error_message)

    async def test_a_cancel_while_queued_for_a_slot_is_honoured(self) -> None:
        # With the ceiling saturated, a leased run waits inside the semaphore.
        # A cancel arriving in that window finds nothing in `_in_flight` to
        # interrupt and the pre-semaphore gate has already passed, so it has
        # to be caught again once the slot is granted — otherwise the run
        # fires anyway, against the operator's explicit ask.
        queue_engine = engine_module.Engine(
            self.tasks,
            self.executor,  # type: ignore[arg-type]
            settings.Scheduler(max_concurrent_runs=1),
        )
        # `holder` keeps the only slot until the cancel commits, so `queued`
        # cannot get the slot first.
        release = self.executor.release = asyncio.Event()
        holder = await self.tasks.create(helpers.build_task(slug='holder'))
        queued = await self.tasks.create(helpers.build_task(slug='queued'))
        async with queue_engine.listening():
            first = asyncio.create_task(queue_engine.run_now(holder))
            try:
                # The slot, not just the lease: the lease is taken before the
                # semaphore is requested, so waiting on it alone leaves the
                # ceiling up for grabs and `queued` could win it and fire.
                await self._wait_for_slot('holder')
                second = asyncio.create_task(queue_engine.run_now(queued))
                await self._wait_for_lease(queued.id)
                queued_run_id = await self._lease_run_id(queued.id)
                await queue_engine.cancel(str(queued_run_id))
            finally:
                release.set()
            run = await asyncio.wait_for(second, timeout=15)
        self.assertEqual('cancelled', run.state)
        self.assertIn('before the request was sent', run.error_message)
        self.assertNotIn('queued', self.executor.fired)
        await asyncio.wait_for(first, timeout=15)

    async def test_a_cancel_while_queued_with_no_listener_is_honoured(
        self,
    ) -> None:
        # No listener, so no NOTIFY reaches `_cancelling`. The cancel commits
        # after the first flag check passed, while the run waits for a slot,
        # so only the flag check after the semaphore can catch it.
        queue_engine = engine_module.Engine(
            self.tasks,
            self.executor,  # type: ignore[arg-type]
            settings.Scheduler(max_concurrent_runs=1),
        )
        # `holder` keeps the only slot until the cancel commits.
        release = self.executor.release = asyncio.Event()
        checked: set[uuid.UUID] = set()
        cancel_requested = self.tasks.cancel_requested

        async def recording(run_id: uuid.UUID) -> bool:
            requested = await cancel_requested(run_id)
            checked.add(run_id)
            return requested

        holder = await self.tasks.create(helpers.build_task(slug='holder'))
        queued = await self.tasks.create(helpers.build_task(slug='queued'))
        with mock.patch.object(self.tasks, 'cancel_requested', recording):
            first = asyncio.create_task(queue_engine.run_now(holder))
            try:
                await self._wait_for_slot('holder')
                second = asyncio.create_task(queue_engine.run_now(queued))
                await self._wait_for_lease(queued.id)
                queued_run_id = await self._lease_run_id(queued.id)
                for _ in range(500):
                    if queued_run_id in checked:
                        break
                    await asyncio.sleep(0.01)
                else:
                    self.fail('the first flag check did not run')
                await self.tasks.request_cancel(str(queued_run_id))
            finally:
                release.set()
            run = await asyncio.wait_for(second, timeout=15)
            await asyncio.wait_for(first, timeout=15)
        self.assertEqual('cancelled', run.state)
        self.assertIn('before the request was sent', run.error_message)
        self.assertNotIn('queued', self.executor.fired)

    async def test_a_replica_not_running_the_job_does_nothing(self) -> None:
        # Every replica gets the NOTIFY; only the owner has a task to cancel.
        self.engine._cancel_local(str(uuid.uuid4()))

    async def test_an_unrequested_cancellation_is_not_swallowed(self) -> None:
        # Shutdown, or whoever awaited the firing going away. Treating that as
        # a cancelled run would invent a cancellation nobody asked for and
        # would break the caller's own cancellation, so it has to propagate.
        self.executor.delay = 30
        task = await self.tasks.create(helpers.build_task())
        firing = asyncio.create_task(self.engine.run_now(task))
        await self._wait_for_lease(task.id)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(firing, timeout=0.5)
        self.assertEqual(
            [],
            [
                run
                for run in await runs.for_task(task.id)
                if run.state == 'cancelled'
            ],
        )

    async def test_cancelling_an_unleased_run_reports_false(self) -> None:
        self.assertFalse(await self.engine.cancel(str(uuid.uuid4())))

    async def test_a_cancelled_run_frees_its_slot(self) -> None:
        # The lease is released in a `finally`, so an interrupted run must not
        # leave the task unable to fire again.
        self.executor.delay = 30
        task = await self.tasks.create(helpers.build_task())
        async with self.engine.listening():
            firing = asyncio.create_task(self.engine.run_now(task))
            await self._wait_for_lease(task.id)
            await self.engine.cancel(str(await self._lease_run_id(task.id)))
            await asyncio.wait_for(firing, timeout=10)
        self.assertEqual([], await self._lease_rows(task.id))

    async def _wait_for_lease(self, task_id: uuid.UUID) -> None:
        for _ in range(500):
            if await self._lease_rows(task_id):
                return
            await asyncio.sleep(0.01)
        self.fail('no lease was taken')

    async def _wait_for_slot(self, slug: str) -> None:
        """Block until `slug` has entered the semaphore and begun executing.

        A lease is taken *before* the slot is requested, so `_wait_for_lease`
        alone does not establish who holds the ceiling. The stub records the
        slug on entry to `execute`, which is past the semaphore.
        """
        for _ in range(500):
            if slug in self.executor.fired:
                return
            await asyncio.sleep(0.01)
        self.fail(f'{slug} never entered the executor')

    async def _lease_run_id(self, task_id: uuid.UUID) -> uuid.UUID:
        leases = await self._lease_rows(task_id)
        self.assertEqual(1, len(leases))
        return leases[0]


class OrganizationScopeTests(EndpointTestCase):
    """A caller sees and makes only the tasks of their organizations."""

    async def test_a_task_of_another_organization_is_hidden(self) -> None:
        await self.given_task(slug='mine')
        theirs = await self.given_task(
            slug='theirs', organization='elsewhere', organization_id='org-x'
        )
        await self.given_task(
            slug='global', organization=None, organization_id=None
        )
        response = await self.client.get('/api/tasks')
        self.assertEqual(['mine'], [row['slug'] for row in response.json()])
        run = runs.start(theirs, datetime.datetime.now(datetime.UTC))
        await runs.record(run)
        for method, path in (
            ('GET', '/api/tasks/theirs'),
            ('GET', '/api/tasks/theirs/runs'),
            ('POST', '/api/tasks/theirs/dry-run'),
            ('POST', '/api/tasks/theirs/pause'),
            ('POST', '/api/tasks/theirs/run'),
            ('DELETE', '/api/tasks/theirs'),
            ('GET', f'/api/runs/{run.run_id}'),
            ('POST', f'/api/runs/{run.run_id}/cancel'),
        ):
            with self.subTest(route=f'{method} {path}'):
                response = await self.client.request(method, path)
                self.assertEqual(404, response.status_code)
        self.assertIsNotNone(await self.tasks.get('theirs'))

    async def test_a_platform_admin_sees_every_task(self) -> None:
        await self.given_task(slug='mine')
        await self.given_task(
            slug='theirs', organization='elsewhere', organization_id='org-x'
        )
        await self.given_task(
            slug='global', organization=None, organization_id=None
        )
        self.in_scope({}, everything=True)
        response = await self.client.get('/api/tasks')
        self.assertEqual(
            ['global', 'mine', 'theirs'],
            [row['slug'] for row in response.json()],
        )

    async def test_include_unscoped_adds_the_tasks_of_no_org(self) -> None:
        await self.given_task(slug='mine')
        await self.given_task(
            slug='theirs', organization='elsewhere', organization_id='org-x'
        )
        await self.given_task(
            slug='global', organization=None, organization_id=None
        )
        url = '/api/tasks?organization=acme&include_unscoped=true'
        # A member does not see the tasks of no organization.
        response = await self.client.get(url)
        self.assertEqual(['mine'], [row['slug'] for row in response.json()])
        self.in_scope({}, everything=True)
        response = await self.client.get(url)
        self.assertEqual(
            ['global', 'mine'], [row['slug'] for row in response.json()]
        )

    async def test_create_in_another_organization_is_refused(self) -> None:
        body = task_body(organization='elsewhere')
        response = await self.client.post('/api/tasks', json=body)
        self.assertEqual(403, response.status_code)
        self.assertIsNone(await self.tasks.get('nightly-recompute'))

    async def test_a_target_organization_is_refused(self) -> None:
        # Only the task has an organization: the path is relative to it.
        body = task_body(
            target={
                'kind': 'api',
                'method': 'POST',
                'path': '/scoring/recompute-all',
                'organization': 'acme',
            },
        )
        response = await self.client.post('/api/tasks', json=body)
        self.assertEqual(422, response.status_code)
        self.assertIsNone(await self.tasks.get('nightly-recompute'))

    async def test_an_org_prefixed_path_is_refused(self) -> None:
        # The path is relative to /organizations/<slug> of the task.
        api = {'kind': 'api', 'method': 'POST'}
        for path in (
            '/organizations/acme/projects',
            '/organizations',
            '/organizations?x=1',
            '/organizations#x',
        ):
            with self.subTest(path=path):
                body = task_body(target={**api, 'path': path})
                response = await self.client.post('/api/tasks', json=body)
                self.assertEqual(422, response.status_code)
                self.assertIn('relative to /organizations/acme', response.text)
        task = await self.given_task()
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[
                {
                    'op': 'replace',
                    'path': '/target/path',
                    'value': '/organizations/acme/projects',
                }
            ],
        )
        self.assertEqual(422, response.status_code)
        # A patch of the query or the body keeps the path of an older
        # task.
        legacy = await self.given_task(
            slug='legacy',
            target={**api, 'path': "/organizations/{{ 'acme' }}/projects"},
        )
        for field, value in (('query', {'x': '1'}), ('body', {'y': 2})):
            with self.subTest(field=field):
                response = await self.client.patch(
                    f'/api/tasks/{legacy.slug}',
                    json=[
                        {
                            'op': 'replace',
                            'path': f'/target/{field}',
                            'value': value,
                        }
                    ],
                )
                self.assertEqual(200, response.status_code, response.text)
        # A task with no organization calls the root path, so it can.
        self.in_scope({}, everything=True)
        body = task_body(
            organization=None,
            slug='rooted',
            target={**api, 'path': '/organizations/acme/projects'},
        )
        response = await self.client.post('/api/tasks', json=body)
        self.assertEqual(201, response.status_code)

    async def test_create_with_no_organization_needs_a_platform_admin(
        self,
    ) -> None:
        body = task_body(organization=None)
        response = await self.client.post('/api/tasks', json=body)
        self.assertEqual(422, response.status_code)
        self.in_scope({}, everything=True)
        response = await self.client.post('/api/tasks', json=body)
        self.assertEqual(201, response.status_code)
        self.assertIsNone(response.json()['organization_id'])

    async def test_create_writes_the_organization_id(self) -> None:
        response = await self.client.post('/api/tasks', json=task_body())
        self.assertEqual('org-acme', response.json()['organization_id'])

    async def test_a_patch_that_moves_the_task_needs_membership(
        self,
    ) -> None:
        task = await self.given_task()
        refused = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[{'op': 'replace', 'path': '/organization', 'value': 'nope'}],
        )
        self.assertEqual(403, refused.status_code)
        moved = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[
                {'op': 'replace', 'path': '/organization', 'value': 'aweber'}
            ],
        )
        self.assertEqual(200, moved.status_code)
        self.assertEqual('org-aweber', moved.json()['organization_id'])
        readonly = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[
                {
                    'op': 'replace',
                    'path': '/organization_id',
                    'value': 'org-x',
                }
            ],
        )
        self.assertEqual(400, readonly.status_code)

    async def test_a_run_records_the_organization_id(self) -> None:
        task = await self.given_task()
        response = await self.client.post(f'/api/tasks/{task.slug}/run')
        self.assertEqual('org-acme', response.json()['organization_id'])
        (run,) = await runs.for_task(task.id)
        self.assertEqual('org-acme', run.organization_id)


class MovedTaskRunTests(EndpointTestCase):
    async def test_a_run_of_a_task_that_moved_away_is_hidden(self) -> None:
        # The run keeps the organization of the task when it fired. The
        # task now is in an organization of which the caller is not a
        # member, so the run must not be readable or cancellable by its
        # old organization.
        task = await self.given_task(created_by=OTHER)
        run = runs.start(task, datetime.datetime.now(datetime.UTC))
        await runs.record(run)
        self.assertEqual('org-acme', run.organization_id)
        await self.tasks.update(
            task.model_copy(
                update={
                    'organization': 'elsewhere',
                    'organization_id': 'org-x',
                }
            ),
            before=task,
        )
        cancel = await self.client.post(f'/api/runs/{run.run_id}/cancel')
        self.assertEqual(404, cancel.status_code)
        read = await self.client.get(f'/api/runs/{run.run_id}')
        self.assertEqual(404, read.status_code)


class PerOrganizationPermissionTests(EndpointTestCase):
    """A permission counts only in the organization of the role that
    gives it."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # Every permission in acme, only read in aweber, none in other.
        self.in_scope(
            MEMBER_ORGS,
            grants={
                'org-acme': set(ALL_PERMISSIONS),
                'org-aweber': {dependencies.READ},
                'org-other': set(),
            },
        )

    async def test_create_needs_the_permission_in_the_organization(
        self,
    ) -> None:
        refused = await self.client.post(
            '/api/tasks', json=task_body(organization='aweber')
        )
        self.assertEqual(403, refused.status_code)
        created = await self.client.post('/api/tasks', json=task_body())
        self.assertEqual(201, created.status_code)

    async def test_a_read_only_organization_cannot_be_managed(self) -> None:
        task = await self.given_task(organization='aweber')
        self.assertEqual(
            200, (await self.client.get(f'/api/tasks/{task.slug}')).status_code
        )
        for method, path in (
            ('POST', f'/api/tasks/{task.slug}/pause'),
            ('POST', f'/api/tasks/{task.slug}/resume'),
            ('POST', f'/api/tasks/{task.slug}/run'),
            ('DELETE', f'/api/tasks/{task.slug}'),
        ):
            with self.subTest(route=f'{method} {path}'):
                response = await self.client.request(method, path)
                self.assertEqual(403, response.status_code)

    async def test_a_move_needs_the_permission_in_the_new_organization(
        self,
    ) -> None:
        task = await self.given_task()
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[
                {'op': 'replace', 'path': '/organization', 'value': 'aweber'}
            ],
        )
        self.assertEqual(403, response.status_code)

    async def test_a_move_needs_create_not_only_write(self) -> None:
        self.in_scope(
            MEMBER_ORGS,
            grants={
                'org-acme': set(ALL_PERMISSIONS),
                'org-aweber': {dependencies.READ, dependencies.WRITE},
            },
        )
        task = await self.given_task()
        response = await self.client.patch(
            f'/api/tasks/{task.slug}',
            json=[
                {'op': 'replace', 'path': '/organization', 'value': 'aweber'}
            ],
        )
        self.assertEqual(403, response.status_code)
        self.assertIn(dependencies.CREATE, response.json()['detail'])

    def test_an_unrestricted_caller_needs_the_permission(self) -> None:
        # A caller that sees everything still needs CREATE to move a task.
        auth = permissions.AuthContext(
            service_account=common_models.ServiceAccount(
                slug='imbi-workflows', display_name='imbi-workflows'
            ),
            auth_method='client_credentials',
            permissions={dependencies.READ, dependencies.WRITE},
        )
        scope = dependencies.Scope(auth, everything=True)
        self.assertTrue(scope.has(dependencies.WRITE, 'org-x'))
        self.assertFalse(scope.has(dependencies.CREATE, 'org-x'))

    async def test_a_task_without_read_or_the_permission_is_404(self) -> None:
        # A member with no permission in the organization of the task
        # does not learn that the task exists.
        self.in_scope(
            MEMBER_ORGS,
            grants={'org-acme': set(), 'org-aweber': set(ALL_PERMISSIONS)},
        )
        task = await self.given_task()
        response = await self.client.post(f'/api/tasks/{task.slug}/pause')
        self.assertEqual(404, response.status_code)
        self.in_scope(
            MEMBER_ORGS,
            grants={
                'org-acme': {dependencies.READ},
                'org-aweber': set(ALL_PERMISSIONS),
            },
        )
        response = await self.client.post(f'/api/tasks/{task.slug}/pause')
        self.assertEqual(403, response.status_code)

    async def test_a_run_of_a_deleted_task_without_read_is_404(self) -> None:
        # Admin without read in the organization of the run: 404, not 403,
        # so that the route does not show that the run exists.
        task = await self.given_task(organization='aweber', created_by=OTHER)
        run = runs.start(task, datetime.datetime.now(datetime.UTC))
        await runs.record(run)
        self.assertTrue(await self.tasks.delete(task.slug))
        self.in_scope(MEMBER_ORGS, grants={'org-aweber': {dependencies.ADMIN}})
        response = await self.client.get(f'/api/runs/{run.run_id}')
        self.assertEqual(404, response.status_code)

    async def test_an_organization_with_no_read_is_hidden(self) -> None:
        await self.given_task(slug='mine')
        await self.given_task(slug='unreadable', organization='other')
        response = await self.client.get('/api/tasks')
        self.assertEqual(['mine'], [row['slug'] for row in response.json()])


class ScopeTests(helpers.TestCase):
    """`dependencies.scope` against the real graph."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await graph.initialize()
        self.db = graph.Graph()
        await self.db.open()
        self.addAsyncCleanup(self.db.close)
        suffix = uuid.uuid4().hex[:10]
        self.a, self.b = f'sa-{suffix}', f'sb-{suffix}'
        self.email = f'scope-{suffix}@example.com'
        self.account = f'scope-sa-{suffix}'
        params = {
            'a': self.a,
            'b': self.b,
            'email': self.email,
            'account': self.account,
            'full': f'full-{suffix}',
            'reader': f'reader-{suffix}',
            'read': dependencies.READ,
            'create': dependencies.CREATE,
        }
        for name in (dependencies.READ, dependencies.CREATE):
            await self.db.execute(
                'MERGE (:Permission {{name: {name}}}) RETURN 1 AS ok',
                {'name': name},
                ['ok'],
            )
        # The user is in a only. The service account is in a with a role
        # that can create tasks, and in b with a role that can only read.
        await self.db.execute(
            'MATCH (pr:Permission {{name: {read}}}),'
            ' (pc:Permission {{name: {create}}})'
            ' CREATE (a:Organization {{id: {a}, slug: {a}, name: {a}}})'
            ' CREATE (b:Organization {{id: {b}, slug: {b}, name: {b}}})'
            ' CREATE (full:Role {{slug: {full}}})'
            ' CREATE (reader:Role {{slug: {reader}}})'
            ' CREATE (full)-[:GRANTS]->(pr)'
            ' CREATE (full)-[:GRANTS]->(pc)'
            ' CREATE (reader)-[:GRANTS]->(pr)'
            ' CREATE (:User {{email: {email}}})-[:MEMBER_OF]->(a)'
            ' CREATE (s:ServiceAccount {{slug: {account}}})'
            ' CREATE (s)-[:MEMBER_OF {{role: {full}}}]->(a)'
            ' CREATE (s)-[:MEMBER_OF {{role: {reader}}}]->(b)'
            ' RETURN 1 AS ok',
            params,
            ['ok'],
        )
        self.addAsyncCleanup(
            self.db.execute,
            'MATCH (n) WHERE n.id IN [{a}, {b}] OR n.email = {email}'
            ' OR n.slug IN [{account}, {full}, {reader}]'
            ' DETACH DELETE n RETURN 1 AS ok',
            params,
            ['ok'],
        )

    def _account(self, **kwargs: typing.Any) -> permissions.AuthContext:
        return permissions.AuthContext(
            service_account=common_models.ServiceAccount(
                slug=self.account, display_name=self.account
            ),
            auth_method='client_credentials',
            **kwargs,
        )

    def _auth(self, *, admin: bool = False) -> permissions.AuthContext:
        return permissions.AuthContext(
            user=common_models.User(
                email=self.email, display_name=self.email, is_admin=admin
            ),
            auth_method='jwt',
        )

    async def test_a_member_gets_only_their_organizations(self) -> None:
        scope = await dependencies.scope(self.db, self._auth())
        self.assertEqual({self.a: self.a}, scope.organizations)
        self.assertFalse(scope.everything)

    async def test_a_platform_admin_gets_every_organization(self) -> None:
        scope = await dependencies.scope(self.db, self._auth(admin=True))
        self.assertTrue(scope.everything)
        self.assertEqual(self.b, await scope.resolve(self.b))
        with self.assertRaises(fastapi.HTTPException) as caught:
            await scope.resolve('no-such-org')
        self.assertEqual(422, caught.exception.status_code)

    async def test_a_scheduler_request_gets_only_shared_organizations(
        self,
    ) -> None:
        # The service account is in a and b; the accountable user in a.
        scope = await dependencies.scope(
            self.db,
            self._account(on_behalf_of=('User', 'email', self.email)),
        )
        self.assertEqual({self.a: self.a}, scope.organizations)

    async def test_an_org_bound_token_gets_only_its_organization(
        self,
    ) -> None:
        scope = await dependencies.scope(
            self.db, self._account(organization_slug=self.b)
        )
        self.assertEqual({self.b: self.b}, scope.organizations)
        unbound = await dependencies.scope(self.db, self._account())
        self.assertEqual(
            {self.a: self.a, self.b: self.b}, unbound.organizations
        )

    async def test_imbi_workflows_gets_every_organization(self) -> None:
        auth = permissions.AuthContext(
            service_account=common_models.ServiceAccount(
                slug=permissions.WORKFLOWS_ACCOUNT,
                display_name='Imbi Workflows',
            ),
            auth_method='client_credentials',
        )
        scope = await dependencies.scope(self.db, auth)
        self.assertTrue(scope.everything)

    async def test_an_org_bound_admin_token_gets_only_its_organization(
        self,
    ) -> None:
        auth = self._auth(admin=True).model_copy(
            update={'organization_slug': self.a}
        )
        scope = await dependencies.scope(self.db, auth)
        self.assertFalse(scope.everything)
        self.assertEqual({self.a: self.a}, scope.organizations)
        # An admin reads where they can write, with no role grant too.
        no_grants = dependencies.Scope(auth, {self.a: self.a})
        self.assertEqual([self.a], no_grants.readable)

    async def test_permissions_are_those_of_the_role_in_each_org(
        self,
    ) -> None:
        scope = await dependencies.scope(
            self.db,
            self._account(
                permissions={dependencies.READ, dependencies.CREATE}
            ),
        )
        self.assertEqual(
            {dependencies.READ, dependencies.CREATE}, scope.grants[self.a]
        )
        self.assertEqual({dependencies.READ}, scope.grants[self.b])
        self.assertCountEqual([self.a, self.b], scope.readable)
        scope.require(dependencies.CREATE, self.a)
        with self.assertRaises(fastapi.HTTPException) as caught:
            scope.require(dependencies.CREATE, self.b)
        self.assertEqual(403, caught.exception.status_code)

    async def test_a_delegated_internal_request_gets_the_accountable_orgs(
        self,
    ) -> None:
        # imbi-workflows sees everything, but not on behalf of a user:
        # then only the organizations of the user (a) count.
        existing = await self.db.execute(
            'MATCH (s:ServiceAccount {{slug: {slug}}}) RETURN s.slug AS slug',
            {'slug': permissions.WORKFLOWS_ACCOUNT},
            ['slug'],
        )
        if not existing:
            # Remove the account only if this test makes it.
            self.addAsyncCleanup(
                self.db.execute,
                'MATCH (s:ServiceAccount {{slug: {slug}}})'
                ' DETACH DELETE s RETURN 1 AS ok',
                {'slug': permissions.WORKFLOWS_ACCOUNT},
                ['ok'],
            )
        await self.db.execute(
            'MATCH (a:Organization {{id: {a}}})'
            ' MERGE (s:ServiceAccount {{slug: {slug}}})'
            ' CREATE (s)-[:MEMBER_OF]->(a)'
            ' RETURN 1 AS ok',
            {'a': self.a, 'slug': permissions.WORKFLOWS_ACCOUNT},
            ['ok'],
        )
        auth = permissions.AuthContext(
            service_account=common_models.ServiceAccount(
                slug=permissions.WORKFLOWS_ACCOUNT,
                display_name='Imbi Workflows',
            ),
            auth_method='client_credentials',
            on_behalf_of=('User', 'email', self.email),
        )
        scope = await dependencies.scope(self.db, auth)
        self.assertFalse(scope.everything)
        self.assertEqual({self.a: self.a}, scope.organizations)

    async def test_a_webhook_of_another_organization_is_refused(
        self,
    ) -> None:
        ours, theirs = (f'wh-{uuid.uuid4().hex[:10]}' for _ in range(2))
        await self.db.execute(
            'MATCH (a:Organization {{id: {a}}}), (b:Organization {{id: {b}}})'
            ' CREATE (:Webhook {{id: {ours}}})-[:BELONGS_TO]->(a)'
            ' CREATE (:Webhook {{id: {theirs}}})-[:BELONGS_TO]->(b)'
            ' RETURN 1 AS ok',
            {'a': self.a, 'b': self.b, 'ours': ours, 'theirs': theirs},
            ['ok'],
        )
        self.addAsyncCleanup(
            self.db.execute,
            'MATCH (w:Webhook) WHERE w.id IN [{ours}, {theirs}]'
            ' DETACH DELETE w RETURN 1 AS ok',
            {'ours': ours, 'theirs': theirs},
            ['ok'],
        )
        scope = await dependencies.scope(self.db, self._auth())

        def target(webhook_id: str) -> models.GatewayTarget:
            return models.GatewayTarget(webhook_id=webhook_id, payload={})

        self.assertIsNone(await scope.webhook_error(self.a, target(ours)))
        self.assertIsNotNone(await scope.webhook_error(self.a, target(theirs)))
        # A task of no organization can deliver to all webhooks.
        self.assertIsNone(await scope.webhook_error(None, target(theirs)))
