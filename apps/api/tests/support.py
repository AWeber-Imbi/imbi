"""Shared test helpers.

Building the FastAPI app via :func:`imbi.api.app.create_app` costs
~130 ms (it registers 255 routes), and the only per-test state on the
app is ``dependency_overrides``. Rebuilding it in every ``setUp`` adds
up to minutes across the suite, so share a single instance and reset
the overrides between tests instead.

Because the app is shared across every test in the process, per-test
state must be torn down reliably even when a subclass overrides
``setUp``/``tearDown`` without chaining to ``super()``. The reset is
therefore registered in :meth:`run` (via ``addCleanup``), which always
runs regardless of subclass overrides:

* ``dependency_overrides`` is cleared so mocked dependencies cannot leak
  into the next test that reuses the cached app.
* Any :class:`starlette.testclient.TestClient` stored as an instance
  attribute is closed so its portal thread/transport is not leaked.

The tests give a caller its permissions in a fake ``AuthContext`` and
seed no ``Role`` nodes. So :func:`run` also makes
``organizations.org_permissions`` return ``AuthContext.permissions``
as it is, instead of the permissions of the caller's role in the
organization, which would be none.
"""

import asyncio
import collections.abc
import contextlib
import datetime
import functools
import typing
import unittest
from unittest import mock

import fastapi
import orjson
import psycopg
import psycopg_pool
import pydantic
from psycopg.types import json as pg_json
from starlette import testclient

from imbi.common import clickhouse, graph, iggy
from imbi.common.iggy import client as iggy_client
from imbi.common.plugins.base import Plugin, PluginManifest
from imbi.common.plugins.registry import RegistryEntry


async def _given_permissions(
    db: object, auth: typing.Any, org_slug: str
) -> set[str]:
    return set(auth.permissions)


def _use_given_permissions(case: unittest.TestCase) -> None:
    from imbi.api.auth import organizations

    patcher = mock.patch.object(
        organizations, 'org_permissions', _given_permissions
    )
    patcher.start()
    case.addCleanup(patcher.stop)


def as_org_member(test_app: fastapi.FastAPI, org_id: str = 'org-1') -> None:
    """Skip the organization membership check: each route sees the
    caller as a member of ``org_id``, and each project as a project of
    it. For tests that mock the graph and do not test the check."""
    from imbi.api.auth import organizations

    test_app.dependency_overrides[organizations.member_org_id] = lambda: org_id
    test_app.dependency_overrides[organizations.member_project_org_id] = (
        lambda: org_id
    )
    test_app.dependency_overrides[organizations.cached_member_org_id] = (
        lambda: org_id
    )


def use_anthropic(
    test_app: fastapi.FastAPI, client: typing.Any = None
) -> None:
    """Give the app ``client`` as its Anthropic client, by default a
    disabled one. The test client runs no lifespan, so a route that asks
    for the client fails without it. The override lasts for the test."""
    from imbi.api.llm import dependencies
    from imbi.common.llm import AnthropicClient

    if client is None:
        client = mock.MagicMock(spec=AnthropicClient)
        client.available = False
    test_app.dependency_overrides[dependencies._get_anthropic_client] = (
        lambda: client
    )


@functools.cache
def shared_app() -> fastapi.FastAPI:
    """Return a process-wide :class:`fastapi.FastAPI` instance."""
    from imbi.api import app

    return app.create_app()


def registry_entry(
    manifest: PluginManifest,
    *,
    plugin_cls: type[Plugin] | None = None,
    package_name: str | None = None,
    package_version: str = '1.0.0',
) -> RegistryEntry:
    """Build a :class:`RegistryEntry` wrapping ``manifest``.

    Centralizes the throwaway-``Plugin`` fixture pattern shared across the
    endpoint tests. When ``plugin_cls`` is omitted a fresh ``Plugin``
    subclass is created and its ``manifest`` attribute set; ``package_name``
    defaults to ``imbi-plugin-<slug>``.
    """
    if plugin_cls is None:

        class _FakePlugin(Plugin):
            pass

        _FakePlugin.manifest = manifest  # type: ignore[misc]
        plugin_cls = _FakePlugin
    return RegistryEntry(
        plugin_cls=plugin_cls,
        manifest=manifest,
        package_name=package_name or f'imbi-plugin-{manifest.slug}',
        package_version=package_version,
    )


def lock_on_execute(db: mock.AsyncMock) -> mock.AsyncMock:
    """Make a mock graph's ``locked`` and ``locked_with_connection``
    run their work on ``db.execute``."""

    async def locked(_key: str, work: typing.Any) -> typing.Any:
        return await work(db.execute)

    async def locked_with_connection(
        _key: str, work: typing.Any
    ) -> typing.Any:
        return await work(db.execute, mock.AsyncMock())

    db.locked.side_effect = locked
    db.locked_with_connection.side_effect = locked_with_connection
    return db


async def until_blocked_by(
    pool: psycopg_pool.AsyncConnectionPool[typing.Any],
    holder: psycopg.AsyncConnection[typing.Any],
    count: int = 1,
) -> None:
    """Return once ``count`` backends wait for an advisory lock of
    ``holder``."""
    pid = holder.info.backend_pid
    async with asyncio.timeout(10):
        while True:
            async with pool.connection() as conn:
                cur = await conn.execute(
                    'SELECT count(*) FROM pg_locks'
                    " WHERE locktype = 'advisory' AND NOT granted"
                    ' AND %s = ANY(pg_blocking_pids(pid))',
                    (pid,),
                )
                row = await cur.fetchone()
                assert row is not None
                if row[0] >= count:
                    return
            await asyncio.sleep(0.02)


async def seed_lineage(
    pool: psycopg_pool.AsyncConnectionPool[typing.Any],
    organization_id: str,
    workflow_id: typing.Any,
    activated_by: str,
    count: int,
    kind: str = 'workflow',
    lineage: str = 'L',
    age: datetime.timedelta = datetime.timedelta(0),
) -> None:
    """Write ``count`` closed runs of origin ``kind`` in ``lineage``,
    made ``age`` before now."""
    async with pool.connection() as conn:
        await conn.execute(
            'INSERT INTO workflow_runtime.runs (id, organization_id,'
            ' workflow_id, version, trigger_node_id, origin_kind, origin_id,'
            ' origin, activated_by, status, created_at) SELECT'
            " gen_random_uuid(), %s, %s, 1, 'start', %s,"
            " gen_random_uuid()::text, %s, %s, 'succeeded', NOW() - %s"
            ' FROM generate_series(1, %s)',
            (
                organization_id,
                workflow_id,
                kind,
                pg_json.Jsonb({'kind': kind, 'lineage': lineage}),
                activated_by,
                age,
                count,
            ),
        )


def lock_on_match(db: mock.AsyncMock) -> mock.AsyncMock:
    """Like :func:`lock_on_execute`, but a model read in the work
    (``cypher.match``, ``MATCH (n:...``) returns ``db.match``."""

    async def execute(
        query: str,
        params: dict[str, typing.Any] | None = None,
        columns: list[str] | None = None,
    ) -> typing.Any:
        if query.startswith('MATCH (n:'):
            found = await db.match(None, params)
            return [{'n': m.model_dump(mode='json')} for m in found]
        return await db.execute(query, params, columns)

    async def locked(_key: str, work: typing.Any) -> typing.Any:
        return await work(execute)

    db.locked.side_effect = locked
    return db


def _reset(case: unittest.TestCase, test_app: fastapi.FastAPI) -> None:
    """Clear shared-app state and close any per-test TestClient."""
    test_app.dependency_overrides.clear()
    for value in list(vars(case).values()):
        if isinstance(value, testclient.TestClient):
            value.close()


class SharedAppTestCase(unittest.TestCase):
    """Base case that reuses one app and resets per-test state.

    The reset (clearing ``dependency_overrides`` and closing any
    ``TestClient`` attributes) is registered as a cleanup so it runs even
    when subclasses override ``setUp``/``tearDown`` without calling
    ``super()``.
    """

    test_app: fastapi.FastAPI

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.test_app = shared_app()

    def run(
        self, result: unittest.result.TestResult | None = None
    ) -> unittest.result.TestResult | None:
        self.addCleanup(_reset, self, self.test_app)
        _use_given_permissions(self)
        use_anthropic(self.test_app)
        return super().run(result)


class SharedAppAsyncTestCase(unittest.IsolatedAsyncioTestCase):
    """``IsolatedAsyncioTestCase`` variant of :class:`SharedAppTestCase`."""

    test_app: fastapi.FastAPI

    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        cls.test_app = shared_app()

    def run(
        self, result: unittest.result.TestResult | None = None
    ) -> unittest.result.TestResult | None:
        self.addCleanup(_reset, self, self.test_app)
        _use_given_permissions(self)
        use_anthropic(self.test_app)
        return super().run(result)


class InternalServiceTestCase(SharedAppAsyncTestCase):
    """Adds fixtures that act as one of Imbi's own services. A subclass
    sets ``graph`` (open) and ``org`` (an organization slug)."""

    graph: graph.Graph
    org: str

    async def act_as_internal_service(
        self,
        slug: str,
        permissions_: collections.abc.Iterable[str] = (
            'ticket:create',
            'ticket:read',
        ),
        on_behalf_of: str | None = None,
        accountable: str | None = None,
    ) -> None:
        """Authenticate as one of Imbi's own services, a member of
        ``org``, narrowed to the user ``on_behalf_of`` when set (as
        ``narrow_to_accountable`` does). ``accountable`` alone names an
        admin accountable principal, which is not narrowed.

        The account can already exist in the shared database, from the
        setup of another test, so it is only deleted when made here.
        """
        from imbi.api import models
        from imbi.api.auth import permissions

        if not await self.graph.execute(
            'MATCH (s:ServiceAccount {{slug: {slug}}}) RETURN s.slug AS slug',
            {'slug': slug},
            ['slug'],
        ):
            self.addAsyncCleanup(
                self.graph.execute,
                'MATCH (s:ServiceAccount {{slug: {slug}}}) DETACH DELETE s'
                ' RETURN 1 AS ok',
                {'slug': slug},
                ['ok'],
            )
        await self.graph.execute(
            """
            MATCH (o:Organization {{slug: {org}}})
            MERGE (s:ServiceAccount {{slug: {slug}}})
            MERGE (s)-[:MEMBER_OF]->(o)
            RETURN s.slug AS slug
            """,
            {'org': self.org, 'slug': slug},
            ['slug'],
        )
        ctx = permissions.AuthContext(
            service_account=models.ServiceAccount(
                slug=slug, display_name=slug
            ),
            auth_method='client_credentials',
            permissions=set(permissions_),
            on_behalf_of=(
                ('User', 'email', on_behalf_of) if on_behalf_of else None
            ),
            accountable=on_behalf_of or accountable,
        )
        self.test_app.dependency_overrides[permissions.get_current_user] = (
            lambda: ctx
        )

    async def grant_role(
        self, role: str, permission: str, member: str, **params: str
    ) -> None:
        """Make ``role`` grant ``permission`` and give it to ``member``.

        ``member`` is a Cypher node pattern such as
        ``(:User {{email: {email}}})``, with its values in ``params``.
        """
        # Two queries: AGE refuses a plan that rescans a CREATE, and a
        # MATCH joined after the CREATE can get such a plan.
        await self.graph.execute(
            'MERGE (p:Permission {{name: {permission}}})'
            ' CREATE (r:Role {{slug: {role}, name: {role}}})'
            ' CREATE (r)-[:GRANTS]->(p) RETURN 1 AS ok',
            {'role': role, 'permission': permission},
            ['ok'],
        )
        await self.graph.execute(
            f'MATCH {member}-[m:MEMBER_OF]->()'
            ' SET m.role = {role} RETURN 1 AS ok',
            {'role': role, **params},
            ['ok'],
        )


async def _sink_payloads(
    stream: str, payloads: list[dict[str, typing.Any]]
) -> None:
    """Insert *payloads* into *stream*'s table the way the sink does."""
    lines = '\n'.join(orjson.dumps(payload).decode() for payload in payloads)
    await clickhouse.client.Clickhouse.get_instance().command(
        f'INSERT INTO {stream} FORMAT JSONEachRow\n{lines}'
    )


@contextlib.contextmanager
def sink_to_clickhouse() -> collections.abc.Generator[None]:
    """Route ``iggy.publish`` and ``publish_rows`` straight into ClickHouse.

    For tests that write through the real code and read the row back
    from the live ClickHouse ``root:services`` boots. The payload is
    what the Iggy ClickHouse sink would receive, inserted with the
    ``JSONEachRow`` format the sink uses, so the row lands as it would
    in production, only without the stream in between.
    """

    async def publish(
        stream: str,
        topic: str,
        models: list[pydantic.BaseModel],
        *,
        columns: list[str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        await _sink_payloads(
            stream, [iggy_client._payload(model, columns) for model in models]
        )

    async def publish_rows(
        stream: str,
        topic: str,
        rows: list[dict[str, typing.Any]],
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        await _sink_payloads(stream, rows)

    with (
        mock.patch.object(
            iggy, 'publish', mock.AsyncMock(side_effect=publish)
        ),
        mock.patch.object(
            iggy, 'publish_rows', mock.AsyncMock(side_effect=publish_rows)
        ),
    ):
        yield


class LiveClickhouseTestCase(unittest.IsolatedAsyncioTestCase):
    """A test against the live ClickHouse that ``root:services`` boots.

    The client binds to the loop that opened it, so each test opens a
    private instance and puts the earlier one back after.
    """

    async def asyncSetUp(self) -> None:
        self._previous = clickhouse.client.Clickhouse._instance
        clickhouse.client.Clickhouse._instance = None
        self.addAsyncCleanup(self._restore_singleton)
        await clickhouse.initialize()
        await clickhouse.setup_schema()

    async def _restore_singleton(self) -> None:
        try:
            await clickhouse.aclose()
        finally:
            clickhouse.client.Clickhouse._instance = self._previous
