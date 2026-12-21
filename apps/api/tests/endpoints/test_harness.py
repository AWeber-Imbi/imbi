"""Tests for runner pools, dispatch, and agent tokens (ADR 0022).

These run against the live Postgres that ``root:services`` boots. Each
pool serves only the organizations of its test, so a claim never takes
a task of another test.
"""

import asyncio
import contextlib
import json
import logging
import typing
import uuid
from collections import abc
from unittest import mock

import httpx
import psycopg

from apps.api.tests.endpoints import test_agent_task_harness
from apps.api.tests.endpoints.test_agent_task_log import ClickHouseTestCase
from imbi.api import agent_tools, models, secret_broker
from imbi.api.auth import password as password_auth
from imbi.api.auth import permissions
from imbi.api.endpoints import harness as harness_api
from imbi.api.endpoints import ticket_harness
from imbi.api.harness import metrics as harness_metrics
from imbi.api.harness import store as harness_store
from imbi.api.harness import sweeper
from imbi.api.secret_broker import store as secret_store
from imbi.api.tickets import reviews
from imbi.api.tickets import store as task_store
from imbi.common import pauses, settings
from imbi.common.llm import drivers

new_id = test_agent_task_harness.new_id


@contextlib.asynccontextmanager
async def paused_harness() -> abc.AsyncIterator[None]:
    """Pause the harness under a name of its own (ADR 0034), so that
    the runners of other tests claim on."""
    service = f'harness-{uuid.uuid4().hex[:8]}'
    async with await psycopg.AsyncConnection.connect(
        str(settings.Postgres().url), autocommit=True
    ) as conn:
        await pauses.pause(conn, service, 'ops', None)
        try:
            with mock.patch.object(
                harness_store.HarnessStore, 'pause_service', service
            ):
                yield
        finally:
            await pauses.resume(conn, service)


class RunnerTestCase(test_agent_task_harness.HarnessTestCase):
    """Fixtures: a pool for ``org`` with the label ``general``."""

    pool_labels: typing.ClassVar[list[str]] = ['general']

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        # The claim evaluates secret grants (MCP servers, plan P7).
        await secret_broker.initialize()
        self.secret_store = secret_store.SecretStore(self.pool)
        self.test_app.dependency_overrides[secret_broker._inject_store] = (
            lambda: self.secret_store
        )
        self.pool_account = models.ServiceAccount(
            id=f'pool-{self.org}',
            slug=f'pool-{self.org}',
            display_name='Pool',
        )
        await self.graph.execute(
            'CREATE (s:ServiceAccount {{id: {slug}, slug: {slug},'
            ' display_name: {slug}, is_active: true}}) RETURN s.id AS id',
            {'slug': self.pool_account.slug},
            ['id'],
        )
        # The owner of a parent task must be able to make agent tasks
        # (the check of child task creation), as with a seeded role.
        await self.grant_role(
            f'runner-{self.org}',
            'ticket:create',
            '(:User {{email: {email}}})',
            email=self.email,
        )
        self.addAsyncCleanup(self._cleanup_harness)
        self.pool_name = await self.make_pool(self.pool_labels, [self.org])
        # A claim resolves the model of the task; without one it closes
        # the task (ADR 0022 amendment).
        self.provider_id = await self.make_provider('anthropic')
        self.default_model = await self.make_model(
            'default', 'claude-test-default', provider=self.provider_id
        )
        await self.set_org_default(self.default_model)

    async def make_default_model(self, org: str) -> None:
        """Give ``org`` a default model, so that its tasks can be
        claimed."""
        provider = await self.make_provider('anthropic', org=org)
        await self.set_org_default(
            await self.make_model(
                'default', 'claude-test-default', org, provider=provider
            ),
            org,
        )

    async def _cleanup_harness(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM harness.pools WHERE name LIKE %s',
                (f'%{self.org}',),
            )
            await conn.execute(
                'DELETE FROM harness.tool_call_counts WHERE agent_id = %s',
                (self.agent_id,),
            )
        await self.graph.execute(
            'MATCH (s:ServiceAccount {{slug: {slug}}}) DETACH DELETE s'
            ' RETURN 1 AS ok',
            {'slug': self.pool_account.slug},
            ['ok'],
        )
        await self.graph.execute(
            'MATCH (r:Role {{slug: {role}}}) DETACH DELETE r RETURN 1 AS ok',
            {'role': f'runner-{self.org}'},
            ['ok'],
        )

    async def make_pool(
        self,
        labels: list[str],
        orgs: list[str],
        name: str = 'general',
        *,
        exclusive: bool = False,
    ) -> str:
        pool = await self.harness.create_pool(
            f'{name}-{self.org}',
            description=None,
            labels=labels,
            organization_ids=orgs,
            service_account=self.pool_account.slug,
            service_account_id=self.pool_account.id,
            exclusive=exclusive,
        )
        return str(pool['name'])

    async def register(self, pool: str | None = None) -> dict[str, typing.Any]:
        """Register a runner of ``pool`` with the pool credential."""
        self.act_as(self.pool_account)
        try:
            response = await self.client.post(
                '/harness/runners',
                json={
                    'pool': pool or self.pool_name,
                    'instance': 'pod-1',
                    'image_version': '1.0',
                },
            )
        finally:
            self.act_as(self.account)
        self.assertEqual(response.status_code, 201, response.text)
        return response.json()

    async def runner_post(
        self, runner: dict[str, typing.Any], path: str, **kwargs: typing.Any
    ) -> httpx.Response:
        return await self.client.post(
            f'/harness/runners/{runner["runner_id"]}/{path}',
            headers={'Authorization': f'Bearer {runner["runner_token"]}'},
            **kwargs,
        )

    async def claim(
        self, runner: dict[str, typing.Any]
    ) -> dict[str, typing.Any] | None:
        response = await self.runner_post(runner, 'claim')
        if response.status_code == 204:
            return None
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def as_agent(
        self,
        token: str,
        method: str,
        path: str,
        body: typing.Any = None,
        org: str | None = None,
    ) -> httpx.Response:
        """Call an ADR 0020 harness route with an agent token."""
        return await self.client.request(
            method,
            self.url(path, org),
            json=body,
            headers={'Authorization': f'Bearer {token}'},
        )

    async def expire(self, runner: dict[str, typing.Any]) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE harness.runners'
                " SET lease_expires_at = NOW() - interval '1 second'"
                ' WHERE id = %s',
                (uuid.UUID(runner['runner_id']),),
            )

    async def end_grace(self, chain_id: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE harness.chains'
                " SET fenced_at = NOW() - interval '1 hour'"
                ' WHERE root_ticket_id = %s',
                (uuid.UUID(chain_id),),
            )

    async def make_version(
        self, snapshot: dict[str, typing.Any], agent_id: str | None = None
    ) -> None:
        """Make version 3 (the pinned version) of an agent."""
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}})'
            ' CREATE (v:AgentVersion {{id: {vid}, agent_id: {id}, n: 3,'
            ' snapshot: {snapshot}, created_by: "x"}})-[:VERSION_OF]->(a)'
            ' RETURN v.id AS id',
            {
                'id': agent_id or self.agent_id,
                'vid': new_id(),
                'snapshot': json.dumps(snapshot),
            },
            ['id'],
        )
        # The version stands for one that the task pinned before its
        # claim, so the tree that the claim froze is out of date. With
        # no frozen tree, a child task reads the tree now.
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE harness.chains SET subagents = NULL'
                ' WHERE organization_id = %s',
                (self.org,),
            )

    async def set_agent(self, agent_id: str, **props: typing.Any) -> None:
        """Set properties of an agent node, as JSON."""
        for name, value in props.items():
            await self.graph.execute(
                f'MATCH (a:Agent {{{{id: {{id}}}}}}) SET a.{name} = {{value}}'
                ' RETURN a.id AS id',
                {'id': agent_id, 'value': json.dumps(value)},
                ['id'],
            )

    def fencer(self, result: bool) -> sweeper.Fencer:
        """Register a fencer that returns ``result`` for this test."""
        calls: list[uuid.UUID] = []

        async def fence(runner_id: uuid.UUID) -> bool:
            calls.append(runner_id)
            return result

        sweeper.register_fencer(fence)
        self.addCleanup(sweeper.unregister_fencer, fence)
        fence.calls = calls  # type: ignore[attr-defined]
        return fence


class RegisterTests(RunnerTestCase):
    async def test_only_the_pool_account_registers(self) -> None:
        response = await self.client.post(
            '/harness/runners', json={'pool': self.pool_name}
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()['detail']['error'], 'pool_forbidden')
        runner = await self.register()
        self.assertTrue(runner['runner_token'].startswith('ihr_'))
        self.assertTrue(runner['executor_token'].startswith('ihe_'))
        self.assertEqual(runner['labels'], ['general'])
        # The runner list shows the labels of the pool as they are now.
        await self.harness.update_pool(
            self.pool_name, {'labels': ['general', 'gpu']}
        )
        (row,) = [
            r
            for r in await self.harness.runners([self.pool_name])
            if str(r['id']) == runner['runner_id']
        ]
        self.assertEqual(row['labels'], ['general', 'gpu'])

    async def test_recreated_service_account_cannot_register(self) -> None:
        # The pool credential cannot be deleted while a pool uses it.
        self.act_as_user()
        self.permissions.add('service_account:delete')
        response = await self.client.delete(
            f'/service-accounts/{self.pool_account.slug}'
        )
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'service_account_in_use'
        )
        # A service account deleted another way and made again with the
        # same slug has a new id, and the pool refuses it.
        await self.graph.execute(
            'MATCH (s:ServiceAccount {{slug: {slug}}}) DETACH DELETE s'
            ' RETURN 1 AS ok',
            {'slug': self.pool_account.slug},
            ['ok'],
        )
        await self.graph.execute(
            'CREATE (s:ServiceAccount {{id: {id}, slug: {slug},'
            ' display_name: {slug}, is_active: true}}) RETURN s.id AS id',
            {'id': f'new-{self.org}', 'slug': self.pool_account.slug},
            ['id'],
        )
        impostor = models.ServiceAccount(
            id=f'new-{self.org}',
            slug=self.pool_account.slug,
            display_name='Pool',
        )
        self.act_as(impostor)
        response = await self.client.post(
            '/harness/runners', json={'pool': self.pool_name}
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()['detail']['error'], 'pool_forbidden')

    async def test_runner_credential_is_checked(self) -> None:
        runner = await self.register()
        other = await self.register()
        response = await self.client.post(
            f'/harness/runners/{runner["runner_id"]}/heartbeat',
            headers={'Authorization': f'Bearer {other["runner_token"]}'},
        )
        self.assertEqual(response.status_code, 401, response.text)
        response = await self.client.post(
            f'/harness/runners/{runner["runner_id"]}/heartbeat',
            headers={'Authorization': f'Bearer {runner["executor_token"]}'},
        )
        self.assertEqual(response.status_code, 401, response.text)
        response = await self.runner_post(runner, 'heartbeat')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['state'], 'idle')

    async def test_executor_credential_finds_its_runner(self) -> None:
        runner = await self.register()
        row = await self.harness.runner_by_executor_credential(
            runner['executor_token']
        )
        assert row is not None
        self.assertEqual(str(row['id']), runner['runner_id'])
        self.assertIsNone(
            await self.harness.runner_by_executor_credential(
                runner['runner_token']
            )
        )


class ClaimTests(RunnerTestCase):
    async def test_two_clients_never_claim_one_task(self) -> None:
        self.act_as_user()
        for _ in range(5):
            response = await self.create_task()
            self.assertEqual(response.status_code, 201, response.text)
        self.act_as(self.account)
        # Two clients, each with three runners, claim at the same time.
        runners = [await self.register() for _ in range(6)]
        claims = await asyncio.gather(*(self.claim(r) for r in runners))
        short_ids = [claim['task']['short_id'] for claim in claims if claim]
        self.assertEqual(len(short_ids), 6)
        self.assertEqual(
            sorted(short_ids), sorted(f'T-{n}' for n in range(1, 7))
        )
        # The queue is empty now; a seventh runner gets nothing.
        self.assertIsNone(await self.claim(await self.register()))
        # A busy runner cannot claim a second chain.
        response = await self.runner_post(runners[0], 'claim')
        self.assertEqual(response.status_code, 409, response.text)

    async def test_a_paused_harness_claims_nothing(self) -> None:
        self.act_as_user()
        response = await self.create_task()
        self.assertEqual(response.status_code, 201, response.text)
        self.act_as(self.account)
        runner = await self.register()
        async with paused_harness():
            self.assertIsNone(await self.claim(runner))
        self.assertIsNotNone(await self.claim(runner))

    async def test_claims_higher_priority_first(self) -> None:
        # T-1 (normal) is the oldest; T-2 is low, T-3 is urgent.
        self.act_as_user()
        for priority in ('low', 'urgent'):
            response = await self.create_task(priority=priority)
            self.assertEqual(response.status_code, 201, response.text)
        self.act_as(self.account)
        order = []
        for _ in range(3):
            claim = await self.claim(await self.register())
            assert claim is not None
            order.append(claim['task']['short_id'])
        self.assertEqual(order, ['T-3', 'T-1', 'T-2'])

    async def test_person_ticket_is_never_claimed(self) -> None:
        self.act_as_user()
        response = await self.client.post(
            self.url(),
            json={
                'assignee_kind': 'person',
                'assignee': self.email,
                'title': 'Rotate the key',
                'description': 'Rotate the deploy key.',
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.act_as(self.account)
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(claim['task']['short_id'], self.task['short_id'])
        # Only the person ticket is left, and no runner takes it.
        self.assertIsNone(await self.claim(await self.register()))

    async def test_claim_returns_bundle_and_token(self) -> None:
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}})'
            ' CREATE (v:AgentVersion {{id: {vid}, agent_id: {id}, n: 3,'
            ' snapshot: {snapshot}, created_by: "x"}})-[:VERSION_OF]->(a)'
            ' RETURN v.id AS id',
            {
                'id': self.agent_id,
                'vid': new_id(),
                'snapshot': json.dumps(
                    {'slug': 'triage', 'prompt_ref': 'ops/triage@prod'}
                ),
            },
            ['id'],
        )
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(claim['task']['short_id'], 'T-1')
        self.assertEqual(claim['chain_id'], self.task['id'])
        self.assertEqual(claim['attempt'], 1)
        self.assertEqual(claim['organization_slug'], self.org)
        self.assertEqual(claim['bundle']['agent_version'], 3)
        self.assertEqual(claim['bundle']['prompt_ref'], 'ops/triage@prod')
        self.assertEqual(claim['bundle']['prompt_version'], 7)

    async def test_claim_pins_the_org_default_model(self) -> None:
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(
            claim['bundle']['model'],
            {
                'slug': 'default',
                'model_id': 'claude-test-default',
                'source': 'org',
            },
        )
        task = await self.task_row()
        self.assertEqual(task['ai_model_id'], self.default_model)
        self.assertEqual(task['ai_provider_id'], self.provider_id)

    async def test_a_stale_claim_does_not_change_the_pin(self) -> None:
        other = await self.make_model(
            'other', 'claude-other', provider=self.provider_id
        )
        claim = await self.claim(await self.register())
        assert claim is not None
        task_id = uuid.UUID(self.task['id'])
        # An earlier attempt is not the current claim.
        await self.harness.pin_model(
            task_id, claim['attempt'] - 1, other, self.provider_id
        )
        self.assertEqual(
            (await self.task_row())['ai_model_id'], self.default_model
        )
        await self.harness.pin_model(
            task_id, claim['attempt'], other, self.provider_id
        )
        self.assertEqual((await self.task_row())['ai_model_id'], other)

    async def test_prompt_model_wins_and_sets_the_prompt_model_id(
        self,
    ) -> None:
        explicit = await self.make_model(
            'explicit', 'claude-explicit', provider=self.provider_id
        )
        prompt = harness_api.BundlePrompt(
            ref='agents/triage@1', system='', model='explicit', model_id='old'
        )
        with mock.patch.object(
            harness_api,
            '_rendered_prompt',
            mock.AsyncMock(return_value=(prompt, None)),
        ):
            claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(claim['bundle']['model']['source'], 'explicit')
        self.assertEqual(
            claim['bundle']['model']['model_id'], 'claude-explicit'
        )
        self.assertEqual(
            claim['bundle']['prompt']['model_id'], 'claude-explicit'
        )
        self.assertEqual((await self.task_row())['ai_model_id'], explicit)

    async def test_team_default_wins_over_the_org_default(self) -> None:
        team_model = await self.make_model(
            'team', 'claude-team', provider=self.provider_id
        )
        team = f'team-{uuid.uuid4().hex[:8]}'
        await self.graph.execute(
            'MATCH (o:Organization {{id: {org}}}), (a:Agent {{id: {agent}}}),'
            ' (m:AIModel {{id: {model}}})'
            ' CREATE (t:Team {{id: {team}, slug: {team}, name: {team}}})'
            ' CREATE (t)-[:BELONGS_TO]->(o) CREATE (a)-[:OWNED_BY]->(t)'
            ' CREATE (t)-[:USES_DEFAULT_MODEL]->(m) RETURN t.id AS id',
            {
                'org': self.org,
                'agent': self.agent_id,
                'model': team_model,
                'team': team,
            },
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (t:Team {{id: {id}}}) DETACH DELETE t RETURN 1 AS ok',
            {'id': team},
            ['ok'],
        )
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(claim['bundle']['model']['source'], 'team')
        self.assertEqual((await self.task_row())['ai_model_id'], team_model)

    async def test_bundle_has_the_subagent_slugs(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        await self.make_version(
            {
                'subagents': [
                    {'agent_id': helper_id, 'instructions': 'Review it.'},
                    {'agent_id': 'gone'},
                ]
            }
        )
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(
            claim['bundle']['subagents'],
            [
                {
                    'agent_id': helper_id,
                    'slug': 'helper',
                    'instructions': 'Review it.',
                },
                {'agent_id': 'gone', 'slug': None, 'instructions': ''},
            ],
        )

    async def test_bundle_folds_the_subagent_tree(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        reviewer_id = await self.make_agent('reviewer', name='Reviewer')
        off_id = await self.make_agent('off', name='Off', enabled=False)
        hidden_id = await self.make_agent('hidden', name='Hidden')
        await self.make_version(
            {'subagents': [{'agent_id': helper_id, 'instructions': 'Fix.'}]}
        )
        await self.set_agent(
            helper_id,
            subagents=[
                {'agent_id': reviewer_id, 'instructions': 'Review it.'},
                {'agent_id': off_id},
            ],
        )
        # A cycle back to the helper, and a subagent behind a disabled
        # agent, add nothing.
        await self.set_agent(reviewer_id, subagents=[{'agent_id': helper_id}])
        await self.set_agent(off_id, subagents=[{'agent_id': hidden_id}])
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(
            claim['bundle']['subagents'],
            [
                {
                    'agent_id': helper_id,
                    'slug': 'helper',
                    'instructions': 'Fix.',
                },
                {
                    'agent_id': reviewer_id,
                    'slug': 'reviewer',
                    'instructions': 'Review it.',
                },
                {'agent_id': off_id, 'slug': 'off', 'instructions': ''},
            ],
        )

    async def test_cycle_to_the_root_uses_the_pinned_root(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        stranger_id = await self.make_agent('stranger', name='Stranger')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})
        await self.set_agent(
            helper_id, subagents=[{'agent_id': self.agent_id}]
        )
        # The current root has a subagent that the pinned version has not.
        await self.set_agent(
            self.agent_id, subagents=[{'agent_id': stranger_id}]
        )
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(
            [s['agent_id'] for s in claim['bundle']['subagents']],
            [helper_id, self.agent_id],
        )

    async def test_claim_freezes_the_subagent_tree(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        reviewer_id = await self.make_agent('reviewer', name='Reviewer')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})
        claim = await self.claim(await self.register())
        assert claim is not None
        # A change to the helper after the claim does not widen the
        # agents that the chain can delegate to.
        await self.set_agent(helper_id, subagents=[{'agent_id': reviewer_id}])

        async def child(slug: str) -> httpx.Response:
            return await self.client.post(
                '/harness/tickets/T-1/children',
                json={
                    'agent_slug': slug,
                    'title': 'Help',
                    'description': 'Help.',
                },
                headers={'Authorization': f'Bearer {claim["agent_token"]}'},
            )

        response = await child('reviewer')
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'subagent_forbidden'
        )
        self.assertEqual((await child('helper')).status_code, 201)

    async def test_bundle_has_the_opt_in_builtin_tools(self) -> None:
        await self.make_version(
            {'tools': {'builtin.Skill': {}, 'imbi.get_me': {}}}
        )
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(claim['bundle']['config']['builtin_tools'], ['Skill'])

    async def test_long_poll_waits_for_a_task(self) -> None:
        runner = await self.register()
        self.assertIsNotNone(await self.claim(runner))
        idle = await self.register()
        response = await self.runner_post(idle, 'claim', params={'wait': 1})
        self.assertEqual(response.status_code, 204, response.text)

    async def test_outside_the_allowlist_gets_nothing(self) -> None:
        pool = await self.make_pool(['general'], [self.other_org], 'other')
        self.assertIsNone(await self.claim(await self.register(pool)))
        self.assertIsNotNone(await self.claim(await self.register()))

    async def test_pool_changes_apply_to_live_runners(self) -> None:
        runner = await self.register()
        await self.harness.update_pool(
            self.pool_name, {'organization_ids': [self.other_org]}
        )
        self.assertIsNone(await self.claim(runner))
        await self.harness.update_pool(
            self.pool_name, {'organization_ids': [self.org]}
        )
        self.assertIsNotNone(await self.claim(runner))

    async def test_agent_disabled_during_a_long_poll(self) -> None:
        self.act_as_user()
        await self.client.post(self.url('T-1/pause'))
        self.act_as(self.account)
        runner = await self.register()
        poll = asyncio.create_task(
            self.runner_post(runner, 'claim', params={'wait': 3})
        )
        await asyncio.sleep(0.5)
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}}) SET a.enabled = false'
            ' RETURN a.id AS id',
            {'id': self.agent_id},
            ['id'],
        )
        self.act_as_user()
        response = await self.client.post(self.url('T-1/resume'))
        self.act_as(self.account)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual((await self.task_row())['status'], 'queued')
        response = await poll
        self.assertEqual(response.status_code, 204, response.text)

    async def test_disabled_agent_is_not_claimed(self) -> None:
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}}) SET a.enabled = false'
            ' RETURN a.id AS id',
            {'id': self.agent_id},
            ['id'],
        )
        self.assertIsNone(await self.claim(await self.register()))

    async def test_paused_and_running_tasks_are_not_claimed(self) -> None:
        self.act_as_user()
        await self.client.post(self.url('T-1/pause'))
        self.act_as(self.account)
        self.assertIsNone(await self.claim(await self.register()))

    async def test_held_task_is_not_claimed(self) -> None:
        # A gating prerequisite holds the task (ADR 0028).
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'held' WHERE id = %s",
                (uuid.UUID(self.task['id']),),
            )
        self.assertIsNone(await self.claim(await self.register()))


class FailedClaimTests(RunnerTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.without_review()

    async def runner_row(self, runner: dict[str, typing.Any]) -> typing.Any:
        (row,) = [
            r
            for r in await self.harness.runners([self.pool_name])
            if str(r['id']) == runner['runner_id']
        ]
        return row

    async def test_task_without_service_account_is_closed(self) -> None:
        await self.graph.execute(
            'MATCH (s:ServiceAccount {{id: {id}}}) DETACH DELETE s'
            ' RETURN 1 AS ok',
            {'id': self.account.id},
            ['ok'],
        )
        runner = await self.register()
        self.assertIsNone(await self.claim(runner))
        task = await self.task_row()
        self.assertEqual(task['status'], 'closed')
        self.assertEqual(task['outcome'], 'unhandled_no_actor')
        self.assertEqual(task['outcome_reason'], 'service_account_missing')
        row = await self.runner_row(runner)
        self.assertEqual(row['state'], 'idle')
        self.assertIsNone(row['chain_id'])
        chain = await self.harness.chain(uuid.UUID(self.task['id']))
        assert chain is not None
        self.assertEqual(chain['state'], 'done')

    def patch_prompt(self, model: str) -> typing.Any:
        prompt = harness_api.BundlePrompt(
            ref='agents/triage@1', system='', model=model, model_id='stale'
        )
        return mock.patch.object(
            harness_api,
            '_rendered_prompt',
            mock.AsyncMock(return_value=(prompt, None)),
        )

    async def assert_closed(
        self, runner: dict[str, typing.Any], reason: str
    ) -> None:
        task = await self.task_row()
        self.assertEqual(task['status'], 'closed')
        self.assertEqual(task['outcome'], 'failed_external')
        self.assertEqual(task['outcome_reason'], reason)
        self.assertEqual((await self.runner_row(runner))['state'], 'idle')

    async def test_restricted_model_of_another_team_is_closed(self) -> None:
        await self.make_model(
            'restricted',
            'claude-restricted',
            provider=self.provider_id,
            access_scope='restricted',
        )
        runner = await self.register()
        # The test agent has no owner team.
        with self.patch_prompt('restricted'):
            self.assertIsNone(await self.claim(runner))
        await self.assert_closed(runner, 'model_not_allowed')

    async def test_model_slug_resolves_in_the_task_organization(
        self,
    ) -> None:
        # A global prompt names a slug that more than one organization
        # has. The run uses the model of the task organization.
        other = await self.make_provider('anthropic', org=self.other_org)
        await self.make_model(
            'shared', 'claude-other-org', self.other_org, provider=other
        )
        await self.make_model(
            'shared', 'claude-org', provider=self.provider_id
        )
        runner = await self.register()
        with self.patch_prompt('shared'):
            claim = await self.claim(runner)
        assert claim is not None
        self.assertEqual(claim['bundle']['prompt']['model_id'], 'claude-org')

    async def test_model_missing_from_the_catalog_is_closed(self) -> None:
        runner = await self.register()
        with self.patch_prompt('renamed-away'):
            self.assertIsNone(await self.claim(runner))
        await self.assert_closed(runner, 'model_not_found')

    async def test_disabled_prompt_model_does_not_fall_through(self) -> None:
        await self.make_model(
            'off', 'claude-off', provider=self.provider_id, enabled=False
        )
        runner = await self.register()
        with self.patch_prompt('off'):
            self.assertIsNone(await self.claim(runner))
        await self.assert_closed(runner, 'model_disabled')

    async def test_no_model_is_closed(self) -> None:
        await self.set_org_default(None)
        runner = await self.register()
        self.assertIsNone(await self.claim(runner))
        await self.assert_closed(runner, 'model_not_configured')

    async def test_render_failure_with_no_model_keeps_its_reason(
        self,
    ) -> None:
        await self.set_org_default(None)
        runner = await self.register()
        with mock.patch.object(
            harness_api,
            '_rendered_prompt',
            mock.AsyncMock(return_value=(None, 'undeclared variable')),
        ):
            self.assertIsNone(await self.claim(runner))
        await self.assert_closed(runner, 'prompt_render_failed')

    async def test_a_private_model_endpoint_is_closed(self) -> None:
        """The runner would send the model key to an address that an
        organization admin chose (SSRF). Only the setting allows it."""
        gateway = await self.make_provider(
            'gateway',
            'openai_compatible',
            base_url='http://10.0.0.5:4000/v1',
            allow_insecure_http=True,
        )
        model = await self.make_model(
            'on-gateway', 'claude-gw', provider=gateway
        )
        await self.set_org_default(model)
        with mock.patch.dict(
            'os.environ', {drivers.ALLOW_PRIVATE_ENV: 'true'}
        ):
            runner = await self.register()
            claim = await self.claim(runner)
        assert claim is not None
        self.assertEqual(
            claim['bundle']['config']['model_upstream']['base_url'],
            'http://10.0.0.5:4000',
        )

    async def test_a_refused_model_endpoint_closes_the_task(self) -> None:
        gateway = await self.make_provider(
            'gateway',
            'openai_compatible',
            base_url='http://169.254.169.254/latest',
            allow_insecure_http=True,
        )
        model = await self.make_model(
            'on-gateway', 'claude-gw', provider=gateway
        )
        await self.set_org_default(model)
        runner = await self.register()
        with mock.patch.dict('os.environ', {drivers.ALLOW_PRIVATE_ENV: ''}):
            self.assertIsNone(await self.claim(runner))
        await self.assert_closed(runner, 'model_endpoint_refused')

    async def test_unsupported_driver_is_closed(self) -> None:
        bedrock = await self.make_provider('bedrock', 'bedrock')
        model = await self.make_model(
            'on-bedrock', 'anthropic.claude', provider=bedrock
        )
        await self.set_org_default(model)
        runner = await self.register()
        self.assertIsNone(await self.claim(runner))
        await self.assert_closed(runner, 'model_unsupported_driver')

    async def test_model_over_its_spend_cap_is_closed(self) -> None:
        with mock.patch.object(
            harness_api.llm_resolve,
            'month_spend',
            mock.AsyncMock(return_value={self.default_model: 5}),
        ):
            await self.graph.execute(
                'MATCH (m:AIModel {{id: {id}}}) SET m.monthly_spend_cap = 5'
                ' RETURN m.id AS id',
                {'id': self.default_model},
                ['id'],
            )
            runner = await self.register()
            self.assertIsNone(await self.claim(runner))
        await self.assert_closed(runner, 'model_spend_cap')

    async def test_failed_outcome_write_releases_the_claim(self) -> None:
        runner = await self.register()
        with (
            self.patch_prompt('renamed-away'),
            mock.patch.object(
                harness_api.tickets.TicketStore,
                'set_outcome',
                side_effect=RuntimeError('boom'),
            ),
            self.assertRaises(RuntimeError),
        ):
            await self.runner_post(runner, 'claim')
        self.assertEqual((await self.runner_row(runner))['state'], 'idle')
        self.assertEqual((await self.task_row())['status'], 'queued')

    async def test_stale_claim_does_not_close_the_newer_attempt(
        self,
    ) -> None:
        task_id = uuid.UUID(self.task['id'])
        newer = await self.register()

        async def newer_attempt(*_args: typing.Any) -> typing.NoReturn:
            # The lease of this claim expires, and a newer attempt on
            # another runner claims the task before the model error is
            # written.
            async with self.pool.connection() as conn:
                await conn.execute(
                    'UPDATE harness.chains SET attempt = attempt + 1,'
                    ' runner_id = %s WHERE root_ticket_id = %s',
                    (uuid.UUID(newer['runner_id']), task_id),
                )
                await conn.execute(
                    'UPDATE harness.claims SET attempt = attempt + 1'
                    ' WHERE ticket_id = %s',
                    (task_id,),
                )
            raise harness_api.llm_resolve.ModelUnusable(
                'not_found', 'x', 'gone'
            )

        runner = await self.register()
        with mock.patch.object(
            harness_api, '_task_model', side_effect=newer_attempt
        ):
            self.assertIsNone(await self.claim(runner))
        task = await self.task_row()
        self.assertNotEqual(task['status'], 'closed')
        self.assertIsNone(task['outcome'])
        chain = await self.harness.chain(task_id)
        assert chain is not None
        # The outcome of the newer attempt still closes the task.
        await self.store.set_outcome(
            self.org,
            'T-1',
            'failed_external',
            'model_not_found',
            harness_api._SYSTEM,
            attempt=chain['attempt'],
        )
        task = await self.task_row()
        self.assertEqual(task['status'], 'closed')
        self.assertEqual(task['outcome_reason'], 'model_not_found')

    async def test_claim_fenced_before_release_stays_with_the_fencers(
        self,
    ) -> None:
        # HAR-2: the lease of the claim expires and the sweep fences
        # the chain before the claim is released.
        self.fencer(True)
        runner = await self.register()

        async def fenced(*_args: typing.Any) -> typing.NoReturn:
            await self.expire(runner)
            await sweeper.sweep_once(self.harness)
            raise harness_api.llm_resolve.ModelUnusable(
                'not_found', 'x', 'gone'
            )

        with mock.patch.object(harness_api, '_task_model', side_effect=fenced):
            await self.runner_post(runner, 'claim')
        chain = await self.harness.chain(uuid.UUID(self.task['id']))
        assert chain is not None
        self.assertEqual(chain['state'], 'fencing')
        self.assertEqual(chain['runner_state'], 'fenced')
        await self.end_grace(self.task['id'])
        await sweeper.sweep_once(self.harness)
        chain = await self.harness.chain(uuid.UUID(self.task['id']))
        assert chain is not None
        self.assertEqual(chain['state'], 'queued')
        # The runner went offline, so the list leaves it out.
        self.assertNotIn(
            runner['runner_id'],
            [
                str(r['id'])
                for r in await self.harness.runners([self.pool_name])
            ],
        )

    async def test_outcome_waits_for_a_concurrent_attempt_increment(
        self,
    ) -> None:
        task_id = uuid.UUID(self.task['id'])
        self.assertIsNotNone(await self.claim(await self.register()))
        chain = await self.harness.chain(task_id)
        assert chain is not None
        async with self.pool.connection() as conn:
            # The lease sweep increments the attempt and has not
            # committed yet when the outcome of the old attempt comes.
            await conn.execute(
                'UPDATE harness.chains SET attempt = attempt + 1'
                ' WHERE root_ticket_id = %s',
                (task_id,),
            )
            outcome = asyncio.create_task(
                self.store.set_outcome(
                    self.org,
                    'T-1',
                    'failed_external',
                    'model_not_found',
                    harness_api._SYSTEM,
                    attempt=chain['attempt'],
                )
            )
            await asyncio.sleep(0.5)
            self.assertFalse(outcome.done())
        with self.assertRaises(task_store.AttemptStale):
            await outcome
        self.assertNotEqual((await self.task_row())['status'], 'closed')

    async def test_failed_response_releases_the_claim(self) -> None:
        runner = await self.register()
        with (
            mock.patch.object(
                harness_api, '_bundle', side_effect=RuntimeError('boom')
            ),
            self.assertRaises(RuntimeError),
        ):
            await self.runner_post(runner, 'claim')
        row = await self.runner_row(runner)
        self.assertEqual(row['state'], 'idle')
        chain = await self.harness.chain(uuid.UUID(self.task['id']))
        assert chain is not None
        self.assertEqual(chain['state'], 'queued')
        self.assertEqual((await self.task_row())['status'], 'queued')
        # The same runner claims the task when the error is gone.
        claim = await self.claim(runner)
        assert claim is not None
        self.assertEqual(claim['task']['short_id'], 'T-1')
        self.assertEqual(claim['attempt'], 1)


class LabelTests(RunnerTestCase):
    agent_settings: typing.ClassVar[dict[str, typing.Any]] = {
        'task_budget': '1',
        'required_labels': ['gpu'],
    }

    async def test_runner_without_the_label_gets_nothing(self) -> None:
        self.assertIsNone(await self.claim(await self.register()))
        pool = await self.make_pool(['general', 'gpu'], [self.org], 'gpu')
        claim = await self.claim(await self.register(pool))
        assert claim is not None
        self.assertEqual(claim['task']['short_id'], 'T-1')

    async def test_label_removed_from_the_pool_applies_at_once(self) -> None:
        pool = await self.make_pool(['general', 'gpu'], [self.org], 'gpu')
        runner = await self.register(pool)
        await self.harness.update_pool(pool, {'labels': ['general']})
        self.assertIsNone(await self.claim(runner))


class SubagentLabelTests(RunnerTestCase):
    async def test_root_needs_the_labels_of_its_subagent_tree(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        gpu_id = await self.make_agent(
            'gpu-helper', name='GPU', settings={'required_labels': ['gpu']}
        )
        await self.set_agent(
            self.agent_id, subagents=[{'agent_id': helper_id}]
        )
        await self.set_agent(helper_id, subagents=[{'agent_id': gpu_id}])
        self.assertIsNone(await self.claim(await self.register()))
        pool = await self.make_pool(['general', 'gpu'], [self.org], 'gpu')
        claim = await self.claim(await self.register(pool))
        assert claim is not None
        self.assertEqual(claim['task']['short_id'], 'T-1')


class ConcurrencyTests(RunnerTestCase):
    agent_settings: typing.ClassVar[dict[str, typing.Any]] = {
        'task_budget': '1',
        'max_concurrent_tasks': 1,
    }

    async def test_agent_limit_holds_across_runners(self) -> None:
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        first, second = await asyncio.gather(
            self.claim(await self.register()),
            self.claim(await self.register()),
        )
        self.assertEqual(
            sorted(c is None for c in (first, second)), [False, True]
        )

    async def test_self_delegated_child_completes_at_limit(self) -> None:
        # The parent holds the agent's only place while it waits for
        # its child, which is the same agent.
        runner = await self.register()
        claim = await self.claim(runner)
        assert claim is not None
        token = claim['agent_token']
        response = await self.as_agent(
            token, 'POST', 'T-1/sessions', {'session_key': 'p'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        await self.make_version({'subagents': [{'agent_id': self.agent_id}]})
        response = await self.client.post(
            '/harness/tickets/T-1/children',
            json={
                'agent_slug': 'triage',
                'title': 'Repo',
                'description': 'One repository.',
            },
            headers={'Authorization': f'Bearer {token}'},
        )
        self.assertEqual(response.status_code, 201, response.text)
        child = response.json()['short_id']
        response = await self.runner_post(runner, 'chain/claim')
        self.assertEqual(response.status_code, 200, response.text)
        child_token = response.json()['agent_token']
        response = await self.as_agent(
            child_token, 'POST', f'{child}/sessions', {'session_key': 'c'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.as_agent(
            child_token, 'POST', f'{child}/outcome', {'outcome': 'done_acted'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.store.get(self.org, child)
        assert task is not None
        self.assertEqual(task['status'], 'closed')
        self.assertEqual(task['outcome'], 'done_acted')


class QueueTests(RunnerTestCase):
    """``GET /harness/pools/{name}/queue`` and the pool gauges."""

    async def credential(self) -> tuple[str, str]:
        """A client credential of the pool's service account."""
        client_id, secret = f'cid-{self.org}', 'pool-secret'
        await self.graph.execute(
            'MATCH (s:ServiceAccount {{slug: {slug}}})'
            ' CREATE (c:ClientCredential {{client_id: {cid},'
            ' client_secret_hash: {hash}, revoked: false}})'
            '-[:OWNED_BY]->(s) RETURN 1 AS ok',
            {
                'slug': self.pool_account.slug,
                'cid': client_id,
                'hash': password_auth.hash_password(secret),
            },
            ['ok'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (c:ClientCredential {{client_id: {cid}}}) DETACH DELETE c'
            ' RETURN 1 AS ok',
            {'cid': client_id},
            ['ok'],
        )
        return client_id, secret

    async def queued(
        self, pool: str | None = None, auth: tuple[str, str] | None = None
    ) -> httpx.Response:
        return await self.client.get(
            f'/harness/pools/{pool or self.pool_name}/queue',
            auth=auth or await self.credential(),
        )

    async def test_a_paused_harness_queues_nothing(self) -> None:
        auth = await self.credential()
        async with paused_harness():
            response = await self.queued(auth=auth)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(), {'pool': self.pool_name, 'queued': 0}
        )

    async def test_counts_the_claimable_tasks(self) -> None:
        auth = await self.credential()
        response = await self.queued(auth=auth)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(), {'pool': self.pool_name, 'queued': 1}
        )
        self.assertIsNotNone(await self.claim(await self.register()))
        self.assertEqual((await self.queued(auth=auth)).json()['queued'], 0)

    async def test_needs_the_pool_credential(self) -> None:
        response = await self.client.get(
            f'/harness/pools/{self.pool_name}/queue'
        )
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.headers['www-authenticate'], 'Basic')
        client_id, _ = await self.credential()
        response = await self.queued(auth=(client_id, 'wrong'))
        self.assertEqual(response.status_code, 401)

    async def test_refuses_another_pools_credential(self) -> None:
        auth = await self.credential()
        other = await self.harness.create_pool(
            f'other-{self.org}',
            description=None,
            labels=['general'],
            organization_ids=[self.org],
            service_account='someone-else',
            service_account_id='someone-else',
        )
        response = await self.queued(other['name'], auth)
        self.assertEqual(response.status_code, 403)
        response = await self.queued(f'missing-{self.org}', auth)
        self.assertEqual(response.status_code, 403)

    async def test_gauges(self) -> None:
        await harness_metrics.refresh(self.harness, self.graph)
        self.assertEqual(
            harness_metrics.QUEUED.labels(self.pool_name)._value.get(), 1
        )
        await self.register()
        await harness_metrics.refresh(self.harness, self.graph)
        self.assertEqual(
            harness_metrics.RUNNERS.labels(
                self.pool_name, 'idle'
            )._value.get(),
            1,
        )
        self.assertEqual(harness_metrics.UP._value.get(), 1)


class QueueLimitTests(RunnerTestCase):
    agent_settings: typing.ClassVar[dict[str, typing.Any]] = {
        'task_budget': '1',
        'max_concurrent_tasks': 2,
        'required_labels': ['general'],
    }

    async def depth(self, pool: str | None = None) -> int:
        row = await self.harness.pool(pool or self.pool_name)
        assert row is not None
        agents, limits = await harness_api.eligible_agents(self.graph)
        return await self.harness.queue_depth(row, agents, limits)

    async def test_free_places_cap_the_count(self) -> None:
        self.act_as_user()
        for _ in range(3):
            await self.create_task()
        self.act_as(self.account)
        # Four tasks wait, but the agent has two places.
        self.assertEqual(await self.depth(), 2)
        await self.claim(await self.register())
        self.assertEqual(await self.depth(), 1)

    async def test_a_chain_counts_once(self) -> None:
        # A chain back in the queue with two queued tasks needs one
        # runner: claim_child gives the rest to that runner.
        row = await self.task_row()
        async with self.pool.connection() as conn:
            await conn.execute(
                'INSERT INTO harness.chains (root_ticket_id, organization_id,'
                " state) VALUES (%s, %s, 'queued')",
                (row['id'], row['organization_id']),
            )
            await conn.execute(
                'UPDATE tickets.tickets SET chain_id = %s WHERE id = %s',
                (row['id'], row['id']),
            )
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        second = await self.task_row('T-2')
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET chain_id = %s WHERE id = %s',
                (row['id'], second['id']),
            )
        self.assertEqual(await self.depth(), 1)

    async def test_a_pool_without_the_label_counts_nothing(self) -> None:
        pool = await self.make_pool(['gpu'], [self.org], 'gpu')
        self.assertEqual(await self.depth(pool), 0)


class ReviewLimitTests(RunnerTestCase):
    """With a full review queue, new agent work of the team waits
    (PRD G7)."""

    agent_settings = QueueLimitTests.agent_settings
    depth = QueueLimitTests.depth

    async def set_limit(self, limit: int | None) -> dict[str, typing.Any]:
        async with self.pool.connection() as conn:
            return await reviews.write(
                conn, self.org, self.team_id, limit, self.email
            )

    async def test_new_work_waits_in_its_place(self) -> None:
        self.addAsyncCleanup(self.set_limit, None)
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET team_id = %s'
                ' WHERE organization_id = %s',
                (self.team_id, self.org),
            )
            # An agent ticket goes back to its owner, a person, for the
            # review.
            await conn.execute(
                "UPDATE tickets.tickets SET status = 'needs_review',"
                " assignee_kind = 'person', assignee = %s, agent_id = NULL,"
                ' agent_version = NULL, service_account_id = NULL'
                " WHERE organization_id = %s AND short_id = 'T-2'",
                (self.email, self.org),
            )
        state = await self.set_limit(1)
        self.assertEqual(state, {'review_limit': 1, 'waiting': 1})
        self.assertEqual(await self.depth(), 0)
        self.assertIsNone(await self.claim(await self.register()))
        # It waits; it is not refused.
        self.assertEqual((await self.task_row())['status'], 'queued')
        # A ticket of another team does not wait.
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        self.assertEqual(await self.depth(), 1)
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(claim['task']['short_id'], 'T-3')
        # Room in the queue: the work goes on, in its place.
        await self.set_limit(2)
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(claim['task']['short_id'], 'T-1')


class ExclusivePoolTests(RunnerTestCase):
    """The agent's T-1 requires ``required``. Each test makes one pool
    and checks whether a runner of it takes T-1; the queue count must
    say the same as the claim (#448)."""

    required: typing.ClassVar[list[str]] = []

    async def asyncSetUp(self) -> None:
        self.agent_settings = {
            'task_budget': '1',
            'required_labels': self.required,
        }
        await super().asyncSetUp()

    async def takes(self, labels: list[str], *, exclusive: bool) -> bool:
        name = await self.make_pool(
            labels, [self.org], 'case', exclusive=exclusive
        )
        row = await self.harness.pool(name)
        assert row is not None
        agents, limits = await harness_api.eligible_agents(self.graph)
        counted = await self.harness.queue_depth(row, agents, limits)
        claimed = await self.claim(await self.register(name))
        self.assertEqual(counted, int(claimed is not None))
        return claimed is not None


class ExclusivePoolGeneralAgentTests(ExclusivePoolTests):
    """An agent that requires no label."""

    async def test_not_in_an_exclusive_pool(self) -> None:
        self.assertFalse(await self.takes(['browser'], exclusive=True))

    async def test_in_a_labeled_pool_that_is_not_exclusive(self) -> None:
        self.assertTrue(await self.takes(['browser'], exclusive=False))

    async def test_in_a_pool_without_labels(self) -> None:
        self.assertTrue(await self.takes([], exclusive=False))


class ExclusivePoolBrowserAgentTests(ExclusivePoolTests):
    """An agent that requires ``browser``."""

    required: typing.ClassVar[list[str]] = ['browser']

    async def test_in_an_exclusive_pool(self) -> None:
        self.assertTrue(await self.takes(['browser'], exclusive=True))

    async def test_in_a_pool_that_is_not_exclusive(self) -> None:
        self.assertTrue(await self.takes(['browser'], exclusive=False))

    async def test_never_in_a_pool_without_labels(self) -> None:
        self.assertFalse(await self.takes([], exclusive=False))


class AgentTokenTests(RunnerTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.runner = await self.register()
        claim = await self.claim(self.runner)
        assert claim is not None
        self.token: str = claim['agent_token']

    async def test_token_works_for_its_chain(self) -> None:
        response = await self.as_agent(
            self.token, 'POST', 'T-1/sessions', {'session_key': 's'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.as_agent(
            self.token,
            'POST',
            'T-1/events',
            {'events': [{'event_id': new_id(), 'type': 'turn'}]},
        )
        self.assertEqual(response.status_code, 201, response.text)
        response = await self.client.get(
            '/harness/tickets/T-1/events',
            headers={'Authorization': f'Bearer {self.token}'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()[-1]['type'], 'turn')
        # Release B removes the old path (ADR 0028).
        response = await self.client.get(
            '/harness/tasks/T-1/events',
            headers={'Authorization': f'Bearer {self.token}'},
        )
        self.assertEqual(response.status_code, 404, response.text)

    async def test_token_for_chain_a_cannot_write_chain_b(self) -> None:
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        other = await self.claim(await self.register())
        assert other is not None
        self.assertEqual(other['task']['short_id'], 'T-2')
        for path, body in await test_agent_task_harness.AccessTests.routes(
            typing.cast('typing.Any', self)
        ):
            with self.subTest(path=path):
                response = await self.as_agent(
                    self.token, 'POST', f'T-2/{path}', body
                )
                self.assertEqual(response.status_code, 403, response.text)
                self.assertEqual(
                    response.json()['detail']['error'], 'chain_forbidden'
                )
        response = await self.client.get(
            '/harness/tickets/T-2/events',
            headers={'Authorization': f'Bearer {self.token}'},
        )
        self.assertEqual(response.status_code, 403, response.text)

    async def test_token_is_refused_in_another_organization(self) -> None:
        response = await self.as_agent(
            self.token,
            'POST',
            'T-1/sessions',
            {'session_key': 's'},
            org=self.other_org,
        )
        self.assertEqual(response.status_code, 403, response.text)

    async def test_token_of_another_agent_is_refused(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})
        response = await self.client.post(
            '/harness/tickets/T-1/children',
            json={
                'agent_slug': 'helper',
                'title': 'Help',
                'description': 'Help out.',
            },
            headers={'Authorization': f'Bearer {self.token}'},
        )
        self.assertEqual(response.status_code, 201, response.text)
        child = response.json()['short_id']
        # The token of the parent's agent cannot work the child.
        response = await self.as_agent(
            self.token, 'POST', f'{child}/sessions', {'session_key': 's'}
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'agent_task_forbidden'
        )

    async def test_harness_task_routes_need_membership(self) -> None:
        await self.graph.execute(
            'MATCH (s:ServiceAccount {{id: {id}}})-[m:MEMBER_OF]->()'
            ' DELETE m RETURN 1 AS ok',
            {'id': self.account.id},
            ['ok'],
        )
        response = await self.client.get(
            '/harness/tickets/T-1/events',
            headers={'Authorization': f'Bearer {self.token}'},
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'organization_forbidden'
        )

    async def test_audience_is_refused_on_other_routes(self) -> None:
        overrides = self.test_app.dependency_overrides
        del overrides[permissions.get_current_user]
        for path in ('', 'T-1', 'T-1/events'):
            with self.subTest(path=path):
                response = await self.client.get(
                    self.url(path),
                    headers={'Authorization': f'Bearer {self.token}'},
                )
                self.assertEqual(response.status_code, 401, response.text)
        response = await self.client.get(
            '/harness/pools',
            headers={'Authorization': f'Bearer {self.token}'},
        )
        self.assertEqual(response.status_code, 401, response.text)

    async def test_pinned_chain_refuses_other_credentials(self) -> None:
        # The client credential of the agent's own service account.
        response = await self.post('sessions', {'session_key': 's'})
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()['detail']['error'], 'chain_pinned')

    async def test_token_ends_with_the_runner(self) -> None:
        response = await self.runner_post(self.runner, 'finish')
        self.assertEqual(response.status_code, 200, response.text)
        # The task is open, so the chain is fenced, not done.
        self.assertEqual(response.json()['chain_state'], 'fencing')
        response = await self.as_agent(
            self.token, 'POST', 'T-1/sessions', {'session_key': 's'}
        )
        self.assertEqual(response.status_code, 401, response.text)
        response = await self.runner_post(self.runner, 'heartbeat')
        self.assertEqual(response.status_code, 401, response.text)


class FencingTests(RunnerTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.runner = await self.register()
        claim = await self.claim(self.runner)
        assert claim is not None
        self.token: str = claim['agent_token']
        self.chain_id: str = claim['chain_id']
        response = await self.as_agent(
            self.token, 'POST', 'T-1/sessions', {'session_key': 's'}
        )
        self.assertEqual(response.status_code, 201, response.text)

    async def chain(self) -> dict[str, typing.Any]:
        chain = await self.harness.chain(uuid.UUID(self.chain_id))
        assert chain is not None
        return chain

    async def test_requeue_waits_for_fencers_and_grace(self) -> None:
        fence = self.fencer(True)
        await self.expire(self.runner)
        await sweeper.sweep_once(self.harness)
        # The fencers ran, but the grace period has not passed.
        chain = await self.chain()
        self.assertEqual(chain['state'], 'fencing')
        self.assertEqual(chain['attempt'], 2)
        self.assertIsNotNone(chain['fencers_ok_at'])
        self.assertEqual(fence.calls, [uuid.UUID(self.runner['runner_id'])])  # type: ignore[attr-defined]
        self.assertEqual((await self.task_row())['status'], 'running')
        # The old attempt is refused at once.
        response = await self.as_agent(
            self.token,
            'POST',
            'T-1/events',
            {'events': [{'event_id': new_id(), 'type': 'turn'}]},
        )
        self.assertEqual(response.status_code, 401, response.text)
        self.assertEqual(response.json()['detail']['error'], 'stale_attempt')
        # No other runner can claim the chain yet.
        self.assertIsNone(await self.claim(await self.register()))

        await self.end_grace(self.chain_id)
        await sweeper.sweep_once(self.harness)
        self.assertEqual((await self.chain())['state'], 'queued')
        task = await self.task_row()
        self.assertEqual(task['status'], 'queued')
        events = await self.events()
        self.assertEqual(
            [e['type'] for e in events[-3:]],
            ['session.closed', 'attempt_marker', 'state.changed'],
        )
        marker = events[-2]
        self.assertEqual(
            marker['payload'], {'attempt': 2, 'reason': 'runner_lost'}
        )
        # A new runner claims the chain in attempt 2.
        claim = await self.claim(await self.register())
        assert claim is not None
        self.assertEqual(claim['task']['short_id'], 'T-1')
        self.assertEqual(claim['attempt'], 2)
        # The token of attempt 1 stays refused.
        response = await self.as_agent(
            self.token, 'POST', 'T-1/sessions', {'session_key': 's2'}
        )
        self.assertEqual(response.status_code, 401, response.text)
        response = await self.as_agent(
            claim['agent_token'], 'POST', 'T-1/sessions', {'session_key': 's2'}
        )
        self.assertEqual(response.status_code, 201, response.text)

    async def test_requeue_runs_change_hooks_for_a_cancelled_task(
        self,
    ) -> None:
        closed: list[dict[str, typing.Any]] = []

        async def hook(task: dict[str, typing.Any], _outbox: bool) -> None:
            if task['status'] == 'closed':
                closed.append(task)

        task_store.register_change_hook(hook)
        self.addCleanup(task_store.unregister_change_hook, hook)
        self.fencer(True)
        response = await self.as_user('POST', 'T-1/cancel')
        self.assertEqual(response.status_code, 200, response.text)
        await self.expire(self.runner)
        await sweeper.sweep_once(self.harness)
        await self.end_grace(self.chain_id)
        await sweeper.sweep_once(self.harness)
        self.assertEqual((await self.task_row())['status'], 'closed')
        self.assertEqual(
            [(t['short_id'], t['status']) for t in closed],
            [('T-1', 'closed')],
        )

    async def test_failing_fencer_keeps_the_chain_fenced(self) -> None:
        self.fencer(True)
        failing = self.fencer(False)
        await self.expire(self.runner)
        await sweeper.sweep_once(self.harness)
        await self.end_grace(self.chain_id)
        await sweeper.sweep_once(self.harness)
        chain = await self.chain()
        self.assertEqual(chain['state'], 'stuck')
        self.assertIn('fence', chain['fence_error'])
        self.assertEqual((await self.task_row())['status'], 'running')
        self.assertNotIn(
            'attempt_marker', [e['type'] for e in await self.events()]
        )
        self.assertIsNone(await self.claim(await self.register()))
        # The stuck chain shows on the runner list.
        (runner,) = [
            r
            for r in await self.harness.runners([self.pool_name])
            if str(r['id']) == self.runner['runner_id']
        ]
        self.assertEqual(runner['state'], 'fenced')
        self.assertEqual(runner['chain_state'], 'stuck')
        # When the fencer works again, the chain goes back to the queue.
        sweeper.unregister_fencer(failing)
        await sweeper.sweep_once(self.harness)
        self.assertEqual((await self.chain())['state'], 'queued')
        self.assertEqual((await self.task_row())['status'], 'queued')

    async def test_stalled_fencer_times_out_as_a_failure(self) -> None:
        async def stall(runner_id: uuid.UUID) -> bool:
            await asyncio.sleep(5)
            return True

        sweeper.register_fencer(stall)
        self.addCleanup(sweeper.unregister_fencer, stall)
        await self.expire(self.runner)
        with mock.patch.object(sweeper, 'FENCER_TIMEOUT_SECONDS', 0.05):
            await sweeper.sweep_once(self.harness)
        chain = await self.chain()
        self.assertEqual(chain['state'], 'stuck')
        self.assertIn('stall', chain['fence_error'])

    async def test_one_bad_chain_does_not_block_the_rest(self) -> None:
        self.fencer(True)
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        other = await self.register()
        claim = await self.claim(other)
        assert claim is not None
        await self.expire(self.runner)
        await self.expire(other)
        real = self.harness.set_fence_result

        async def fail_first(
            chain: dict[str, typing.Any], error: str | None
        ) -> typing.Any:
            if str(chain['root_ticket_id']) == self.chain_id:
                raise RuntimeError('bad chain')
            return await real(chain, error)

        with mock.patch.object(
            self.harness, 'set_fence_result', side_effect=fail_first
        ):
            await sweeper.sweep_once(self.harness)
        bad = await self.chain()
        good = await self.harness.chain(uuid.UUID(claim['chain_id']))
        assert good is not None
        self.assertIsNone(bad['fencers_ok_at'])
        self.assertIsNotNone(good['fencers_ok_at'])

    async def test_finish_fences_a_claim_made_after_its_auth(self) -> None:
        # HAR-1: /finish reads the idle runner, then a claim pins a
        # chain to it before the finish transaction starts.
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        runner = await self.register()
        real = self.harness.finish
        claims: list[dict[str, typing.Any] | None] = []

        async def claim_first(runner_id: uuid.UUID) -> typing.Any:
            claims.append(await self.claim(runner))
            return await real(runner_id)

        with mock.patch.object(
            self.harness, 'finish', side_effect=claim_first
        ):
            response = await self.runner_post(runner, 'finish')
        self.assertEqual(response.status_code, 200, response.text)
        (claim,) = claims
        assert claim is not None
        chain = await self.harness.chain(uuid.UUID(claim['chain_id']))
        assert chain is not None
        self.assertEqual(chain['state'], 'fencing')
        self.assertEqual(chain['runner_state'], 'fenced')

    async def test_stale_fencer_failure_keeps_a_recorded_success(
        self,
    ) -> None:
        # HAR-3: two API replicas run the fencers of one chain. The
        # failure of one comes after the success of the other.
        await self.expire(self.runner)
        await self.harness.expire_leases()
        chain = await self.chain()
        await self.harness.set_fence_result(chain, None)
        await self.harness.set_fence_result(chain, 'fencers failed: x')
        chain = await self.chain()
        self.assertEqual(chain['state'], 'fencing')
        self.assertIsNotNone(chain['fencers_ok_at'])

    async def test_rejected_stale_failure_logs_no_stuck_chain(
        self,
    ) -> None:
        # HAR-3: the sweeper has a chain row from before the success of
        # another replica. Its failure is rejected, so it logs nothing.
        self.fencer(False)
        await self.expire(self.runner)
        await self.harness.expire_leases()
        stale = await self.chain()
        await self.harness.set_fence_result(stale, None)
        with (
            mock.patch.object(
                self.harness, 'fencing_chains', return_value=[stale]
            ),
            self.assertNoLogs(sweeper.LOGGER, logging.WARNING),
        ):
            await sweeper.sweep_once(self.harness)
        self.assertEqual((await self.chain())['state'], 'fencing')

    async def test_finish_after_all_tasks_close_is_done(self) -> None:
        response = await self.as_agent(
            self.token, 'POST', 'T-1/outcome', {'outcome': 'done_acted'}
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.runner_post(self.runner, 'finish')
        self.assertEqual(response.json()['chain_state'], 'done')


class ChildTaskTests(RunnerTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.runner = await self.register()
        claim = await self.claim(self.runner)
        assert claim is not None
        self.token: str = claim['agent_token']
        self.chain_id: str = claim['chain_id']

    async def child(
        self, agent_slug: str, **body: typing.Any
    ) -> httpx.Response:
        return await self.client.post(
            '/harness/tickets/T-1/children',
            json={
                'agent_slug': agent_slug,
                'title': 'Help',
                'description': 'Help out.',
                **body,
            },
            headers={'Authorization': f'Bearer {self.token}'},
        )

    async def test_child_needs_the_runner_labels(self) -> None:
        gpu_id = await self.make_agent(
            'gpu-helper', name='GPU', settings={'required_labels': ['gpu']}
        )
        await self.make_version({'subagents': [{'agent_id': gpu_id}]})
        response = await self.child('gpu-helper')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'runner_label_missing'
        )

    async def test_child_agent_must_be_a_subagent(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        await self.make_agent('stranger', name='Stranger')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})
        response = await self.child('stranger')
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'subagent_forbidden'
        )
        self.assertEqual(
            (await self.child('helper')).status_code, 201, 'a subagent'
        )

    async def test_chain_that_does_not_run_makes_no_child(self) -> None:
        await self.helper()
        real = harness_store.HarnessStore.chain
        calls = 0

        async def stops_after_the_token_check(
            store: harness_store.HarnessStore, chain_id: uuid.UUID
        ) -> typing.Any:
            nonlocal calls
            calls += 1
            row = await real(store, chain_id)
            # The token check reads the chain first; then it stops.
            return row if calls == 1 else {**row, 'state': 'fencing'}

        with mock.patch.object(
            harness_store.HarnessStore, 'chain', stops_after_the_token_check
        ):
            response = await self.child('helper')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'chain_not_running'
        )

    async def test_chain_that_stops_before_the_insert_makes_no_child(
        self,
    ) -> None:
        await self.helper()
        real = task_store.TicketStore.create

        async def stop_then_create(
            store: task_store.TicketStore, *args: typing.Any
        ) -> typing.Any:
            # The chain stops after the checks, before the insert.
            async with self.pool.connection() as conn:
                await conn.execute(
                    "UPDATE harness.chains SET state = 'fencing'"
                    ' WHERE root_ticket_id = %s',
                    (uuid.UUID(self.chain_id),),
                )
            return await real(store, *args)

        with mock.patch.object(
            task_store.TicketStore, 'create', stop_then_create
        ):
            response = await self.child('helper')
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'chain_not_running'
        )

    async def test_root_delegates_to_a_folded_subagent(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        reviewer_id = await self.make_agent('reviewer', name='Reviewer')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})
        await self.set_agent(helper_id, subagents=[{'agent_id': reviewer_id}])
        response = await self.child('reviewer')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['agent_id'], reviewer_id)

    async def test_refusals_name_the_subagents(self) -> None:
        await self.helper()
        await self.make_agent('stranger', name='Stranger')
        response = await self.child('stranger')
        self.assertEqual(response.status_code, 403, response.text)
        self.assertIn(
            'its subagents are: helper', response.json()['detail']['message']
        )
        response = await self.child('watchbee-judge')
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(
            response.json()['detail'],
            "Agent 'watchbee-judge' not found; the subagents of this "
            'agent are: helper',
        )

    async def test_agent_id_survives_a_rename(self) -> None:
        helper_id = await self.make_agent('watchbee-judge', name='Judge')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}}) SET a.slug = {slug} RETURN a',
            {'id': helper_id, 'slug': 'deploy-health-check'},
            ['a'],
        )
        response = await self.child('watchbee-judge')
        self.assertEqual(response.status_code, 422, response.text)
        self.assertIn('deploy-health-check', response.json()['detail'])
        response = await self.child('watchbee-judge', agent_id=helper_id)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['agent_id'], helper_id)

    async def test_agent_id_must_be_a_subagent(self) -> None:
        await self.helper()
        stranger_id = await self.make_agent('stranger', name='Stranger')
        response = await self.child('helper', agent_id=stranger_id)
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'subagent_forbidden'
        )

    async def test_output_fields_become_the_output_schema(self) -> None:
        await self.helper()
        response = await self.child(
            'helper',
            output_fields=[
                {'name': 'merged', 'type': 'boolean'},
                {'name': 'note', 'type': 'string', 'required': False},
            ],
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            response.json()['output_schema'],
            {
                'type': 'object',
                'properties': {
                    'merged': {'type': 'boolean'},
                    'note': {'type': 'string'},
                },
                'required': ['merged'],
                'additionalProperties': False,
            },
        )
        response = await self.child('helper', title='Plain')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertIsNone(response.json()['output_schema'])
        response = await self.child(
            'helper',
            title='Bad',
            output_fields=[{'name': 'Bad Name', 'type': 'string'}],
        )
        self.assertEqual(response.status_code, 422, response.text)

    async def test_agent_delegates_to_itself_one_level(self) -> None:
        await self.make_version({'subagents': [{'agent_id': self.agent_id}]})
        response = await self.child('triage')
        self.assertEqual(response.status_code, 201, response.text)
        child = response.json()
        self.assertEqual(child['agent_id'], self.agent_id)
        response = await self.runner_post(self.runner, 'chain/claim')
        self.assertEqual(response.status_code, 200, response.text)
        claim = response.json()
        self.assertEqual(claim['task']['short_id'], child['short_id'])
        # A child ticket starts no children: it gets no subagents, and
        # the harness refuses one.
        self.assertEqual(claim['bundle']['subagents'], [])
        response = await self.client.post(
            f'/harness/tickets/{child["short_id"]}/children',
            json={
                'agent_slug': 'triage',
                'title': 'Deeper',
                'description': 'Go deeper.',
            },
            headers={'Authorization': f'Bearer {claim["agent_token"]}'},
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(
            response.json()['detail']['error'], 'delegation_depth'
        )

    async def required_field(self) -> None:
        """Add a blueprint that a child ticket matches, with a required
        field. A child ticket is a ``task`` with no labels, so this
        global blueprint matches it. The cleanup removes it."""
        bp = models.Blueprint(
            name=f'Child fields {uuid.uuid4().hex}',
            type='Ticket',
            filter={'ticket_type': ['task']},
            json_schema=models.Schema.model_validate(
                {
                    'type': 'object',
                    'properties': {'severity': {'type': 'string'}},
                    'required': ['severity'],
                }
            ),
        )
        await self.graph.create(bp)
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (b:Blueprint {{id: {id}}}) DETACH DELETE b RETURN 1 AS ok',
            {'id': bp.id},
            ['ok'],
        )

    async def helper(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})

    async def test_child_needs_required_custom_fields(self) -> None:
        await self.helper()
        await self.required_field()
        response = await self.child('helper')
        self.assertEqual(response.status_code, 422, response.text)
        detail = response.json()['detail']
        self.assertEqual(detail['error'], 'custom_fields_invalid')
        self.assertEqual([m['field'] for m in detail['missing']], ['severity'])
        response = await self.child(
            'helper', custom_fields={'severity': 'sev2'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            response.json()['custom_fields'], {'severity': 'sev2'}
        )

    async def test_child_gets_the_values_of_the_parent(self) -> None:
        await self.helper()
        await self.required_field()
        async with self.pool.connection() as conn:
            await conn.execute(
                'UPDATE tickets.tickets SET custom_fields = %s'
                " WHERE organization_id = %s AND short_id = 'T-1'",
                (json.dumps({'severity': 'sev1', 'hidden': 'x'}), self.org),
            )
        response = await self.child('helper')
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            response.json()['custom_fields'], {'severity': 'sev1'}
        )
        # A value that the child sends wins.
        response = await self.child(
            'helper', title='Again', custom_fields={'severity': 'sev3'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            response.json()['custom_fields'], {'severity': 'sev3'}
        )

    async def test_repeat_returns_the_child_before_the_check(self) -> None:
        await self.helper()
        first = await self.child('helper', idempotency_key='child-1')
        self.assertEqual(first.status_code, 201, first.text)
        await self.required_field()
        again = await self.child('helper', idempotency_key='child-1')
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()['id'], first.json()['id'])

    async def test_owner_must_still_make_tasks(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})
        await self.graph.execute(
            'MATCH (:User {{email: {email}}})-[m:MEMBER_OF]->'
            '(:Organization {{slug: {org}}}) DELETE m RETURN 1 AS ok',
            {'email': self.email, 'org': self.org},
            ['ok'],
        )
        response = await self.child('helper')
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(response.json()['detail']['error'], 'owner_forbidden')

    async def test_repeat_finds_a_child_of_the_old_origin_kind(self) -> None:
        # A pod of the release before B wrote the child as ``task`` (ADR
        # 0028).
        helper_id = await self.make_agent('helper', name='Helper')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})
        response = await self.child('helper', idempotency_key='k')
        self.assertEqual(response.status_code, 201, response.text)
        child = response.json()
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET origin_kind = 'task'"
                ' WHERE id = %s',
                (child['id'],),
            )
        repeat = await self.child('helper', idempotency_key='k')
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()['id'], child['id'])

    async def test_only_the_chain_runner_claims_the_child(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})
        response = await self.child('helper', idempotency_key='k')
        self.assertEqual(response.status_code, 201, response.text)
        child = response.json()
        self.assertEqual(child['chain_id'], self.chain_id)
        self.assertEqual(child['origin']['kind'], 'ticket')
        self.assertEqual(child['origin']['task_id'], self.task['id'])
        self.assertEqual(child['agent_id'], helper_id)
        repeat = await self.child('helper', idempotency_key='k')
        self.assertEqual(repeat.status_code, 200, repeat.text)
        self.assertEqual(repeat.json()['id'], child['id'])
        # Another runner cannot claim it.
        self.assertIsNone(await self.claim(await self.register()))
        response = await self.runner_post(self.runner, 'chain/claim')
        self.assertEqual(response.status_code, 200, response.text)
        claim = response.json()
        self.assertEqual(claim['task']['short_id'], child['short_id'])
        # The child's token works for the child, as its own agent.
        response = await self.as_agent(
            claim['agent_token'],
            'POST',
            f'{child["short_id"]}/sessions',
            {'session_key': 's'},
        )
        self.assertEqual(response.status_code, 201, response.text)
        # A child is claimed one time per attempt.
        response = await self.runner_post(self.runner, 'chain/claim')
        self.assertEqual(response.status_code, 204, response.text)


class AttachProjectTests(RunnerTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        claim = await self.claim(await self.register())
        assert claim is not None
        self.token: str = claim['agent_token']
        suffix = uuid.uuid4().hex[:8]
        self.extra = {
            'id': f'px-{suffix}',
            'slug': f'coderabbit-{suffix}',
            'dup_a': f'pa-{suffix}',
            'dup_b': f'pb-{suffix}',
            'dup': f'dup-{suffix}',
        }
        await self.graph.execute(
            """
            MATCH (t:Team {{id: {team}}})
            CREATE (p:Project {{id: {id}, slug: {slug}, name: 'CR'}})
            CREATE (p)-[:OWNED_BY]->(t)
            CREATE (a:Project {{id: {dup_a}, slug: {dup}, name: 'A'}})
            CREATE (a)-[:OWNED_BY]->(t)
            CREATE (b:Project {{id: {dup_b}, slug: {dup}, name: 'B'}})
            CREATE (b)-[:OWNED_BY]->(t)
            RETURN p.id AS id
            """,
            {'team': self.team_id, **self.extra},
            ['id'],
        )
        self.addAsyncCleanup(
            self.graph.execute,
            'MATCH (p:Project) WHERE p.id IN {ids} DETACH DELETE p'
            ' RETURN 1 AS ok',
            {'ids': [self.extra[k] for k in ('id', 'dup_a', 'dup_b')]},
            ['ok'],
        )

    async def attach(self, project: str) -> httpx.Response:
        return await self.client.put(
            f'/harness/tickets/T-1/projects/{project}',
            headers={'Authorization': f'Bearer {self.token}'},
        )

    async def test_attach_by_slug_or_id(self) -> None:
        response = await self.attach(self.extra['slug'])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                'project_id': self.extra['id'],
                'project_slug': self.extra['slug'],
                'secrets': [],
            },
        )
        # A repeat by id changes nothing.
        response = await self.attach(self.extra['id'])
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.store.get(self.org, 'T-1')
        assert task is not None
        self.assertEqual(
            [p['project_id'] for p in task['projects']].count(
                self.extra['id']
            ),
            1,
        )
        events = [
            e
            for e in await self.store.events(task['id'], 0, 1000)
            if e['type'] == 'project.associated'
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['actor_kind'], 'agent')
        self.assertEqual(events[0]['actor_id'], task['agent_id'])

    async def test_unknown_or_ambiguous_project_is_422(self) -> None:
        for project in ('p-missing', self.extra['dup']):
            with self.subTest(project=project):
                response = await self.attach(project)
                self.assertEqual(response.status_code, 422, response.text)
        # An id wins over a slug that other projects share.
        response = await self.attach(self.extra['dup_a'])
        self.assertEqual(response.status_code, 200, response.text)

    async def test_attach_lists_the_secrets_for_the_new_projects(
        self,
    ) -> None:
        response = await self.attach(self.extra['dup_a'])
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.store.get(self.org, 'T-1')
        assert task is not None
        before = [p['project_id'] for p in task['projects']]
        row = {
            'reference': 'secret://github/token',
            'description': '',
            'allowed_fields': [],
            'purposes': ['github_write'],
        }
        with mock.patch.object(
            self.secret_store,
            'agent_references',
            mock.AsyncMock(return_value=[row]),
        ) as references:
            response = await self.attach(self.extra['id'])
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['secrets'], [row])
            references.assert_awaited_once_with(
                task['organization_id'],
                task['agent_id'],
                [*before, self.extra['id']],
                org_wide=True,
            )
            references.reset_mock()
            response = await self.detach(self.extra['id'])
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['secrets'], [row])
            references.assert_awaited_once_with(
                task['organization_id'],
                task['agent_id'],
                before,
                org_wide=True,
            )

    async def detach(self, project: str) -> httpx.Response:
        return await self.client.delete(
            f'/harness/tickets/T-1/projects/{project}',
            headers={'Authorization': f'Bearer {self.token}'},
        )

    async def test_detach_by_slug_or_id(self) -> None:
        for project in (self.extra['id'], self.extra['dup_a']):
            response = await self.attach(project)
            self.assertEqual(response.status_code, 200, response.text)
        response = await self.detach(self.extra['slug'])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(
            response.json(),
            {
                'project_id': self.extra['id'],
                'project_slug': self.extra['slug'],
                'secrets': [],
            },
        )
        # A repeat by id changes nothing.
        response = await self.detach(self.extra['id'])
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.store.get(self.org, 'T-1')
        assert task is not None
        self.assertNotIn(
            self.extra['id'], [p['project_id'] for p in task['projects']]
        )
        events = [
            e
            for e in await self.store.events(task['id'], 0, 1000)
            if e['type'] == 'project.dissociated'
        ]
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['actor_kind'], 'agent')
        self.assertEqual(events[0]['actor_id'], task['agent_id'])

    async def test_detach_keeps_the_last_project(self) -> None:
        response = await self.attach(self.extra['dup_a'])
        self.assertEqual(response.status_code, 200, response.text)
        task = await self.store.get(self.org, 'T-1')
        assert task is not None
        for row in task['projects']:
            if row['project_id'] != self.extra['dup_a']:
                response = await self.detach(row['project_id'])
                self.assertEqual(response.status_code, 200, response.text)
        response = await self.detach(self.extra['dup_a'])
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json()['detail']['error'], 'last_project')

    async def test_detach_unknown_project_is_422(self) -> None:
        response = await self.detach('p-missing')
        self.assertEqual(response.status_code, 422, response.text)


class HistoryTests(RunnerTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        claim = await self.claim(await self.register())
        assert claim is not None
        self.token: str = claim['agent_token']
        person = task_store.Actor('human', self.email, 'web')
        await self.store.reply(self.org, 'T-1', 'First comment.', person)
        _task, request, _ = await self.store.open_request(
            self.org,
            'T-1',
            task_store.NewRequest(
                'feedback', 'Which branch?', None, None, None, None, None, None
            ),
            task_store.Actor('agent', self.agent_id, 'harness'),
        )
        await self.store.resolve_request(
            self.org,
            'T-1',
            request['id'],
            task_store.Resolution('answered', 'main', ['no force'], None),
            person,
        )
        await self.store.reply(self.org, 'T-1', 'Last comment.', person)

    async def history(self, **params: int) -> dict[str, typing.Any]:
        response = await self.client.get(
            '/harness/tickets/T-1/history',
            params=params,
            headers={'Authorization': f'Bearer {self.token}'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_history_is_oldest_first(self) -> None:
        await self.without_review()
        # A closed prerequisite that a webhook started.
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        person = task_store.Actor('human', self.email, 'web')
        await self.store.set_outcome(
            self.org, 'T-2', 'failed_external', 'down', person, None
        )
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET origin_kind = 'webhook'"
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, 'T-2'),
            )
        await self.store.add_dependency(self.org, 'T-1', 'T-2', person)
        body = await self.history()
        self.assertEqual(body['cut'], 0)
        entries = body['entries']
        self.assertEqual(
            [e['kind'] for e in entries],
            ['comment', 'request', 'comment', 'prerequisite'],
        )
        self.assertEqual(
            entries[3]['text'],
            'T-2 Look at the build: closed, failed_external (down)',
        )
        self.assertTrue(entries[3]['webhook'])
        self.assertEqual(entries[0]['text'], 'First comment.')
        self.assertEqual(entries[0]['actor'], self.email)
        self.assertEqual(
            entries[1]['text'],
            'feedback request "Which branch?": answered\n'
            'Answer: main\nConstraints: no force',
        )
        self.assertFalse(any(e['webhook'] for e in entries[:3]))

    async def test_last_agent_message_of_a_session_is_its_result(
        self,
    ) -> None:
        response = await self.as_agent(
            self.token, 'POST', 'T-1/sessions', {'session_key': 's'}
        )
        self.assertEqual(response.status_code, 201, response.text)
        session_id = response.json()['session']['id']

        def turn(kind: str, body: str, actor: str = 'agent') -> dict:
            return {
                'event_id': new_id(),
                'type': 'turn',
                'actor_kind': actor,
                'payload': {'kind': kind, 'body': body},
            }

        response = await self.as_agent(
            self.token,
            'POST',
            'T-1/events',
            {
                'session_id': session_id,
                'events': [
                    turn('text', 'Working on it.'),
                    turn('text', 'Found F01 and F02.'),
                    turn('thinking', 'Done, I think.'),
                    turn('text', 'Subagent notes.', 'subagent'),
                ],
            },
        )
        self.assertEqual(response.status_code, 201, response.text)
        entries = (await self.history())['entries']
        [result] = [e for e in entries if e['kind'] == 'result']
        self.assertEqual(result['text'], 'Found F01 and F02.')
        self.assertEqual(result['actor'], self.agent_id)
        self.assertTrue(result['webhook'])

    async def test_max_seq_leaves_out_later_comments(self) -> None:
        # A comment written after the session opened is an event after
        # last_seq; the history must not repeat it.
        async with self.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT max(e.seq) FROM tickets.events e'
                ' JOIN tickets.tickets t ON t.id = e.ticket_id'
                ' WHERE t.organization_id = %s AND t.short_id = %s',
                (self.org, 'T-1'),
            )
            row = await cursor.fetchone()
        assert row is not None
        person = task_store.Actor('human', self.email, 'web')
        await self.store.reply(self.org, 'T-1', 'Late comment.', person)
        texts = [e['text'] for e in (await self.history())['entries']]
        self.assertIn('Late comment.', texts)
        entries = (await self.history(max_seq=row[0]))['entries']
        self.assertEqual(
            [e['kind'] for e in entries], ['comment', 'request', 'comment']
        )
        self.assertNotIn('Late comment.', [e['text'] for e in entries])

    async def test_request_of_a_webhook_ticket_is_untrusted(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET origin_kind = 'webhook'"
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, 'T-1'),
            )
        entries = (await self.history())['entries']
        self.assertEqual(
            [(e['kind'], e['webhook']) for e in entries],
            [('comment', False), ('request', True), ('comment', False)],
        )

    async def test_child_of_an_agent_is_untrusted(self) -> None:
        # The agent of a webhook ticket can quote the payload in a title.
        async with self.pool.connection() as conn:
            await conn.execute(
                "UPDATE tickets.tickets SET origin_kind = 'webhook'"
                ' WHERE organization_id = %s AND short_id = %s',
                (self.org, 'T-1'),
            )
        helper_id = await self.make_agent('helper', name='Helper')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})
        response = await self.client.post(
            '/harness/tickets/T-1/children',
            json={
                'agent_slug': 'helper',
                'title': 'Quoted payload',
                'description': 'Help out.',
            },
            headers={'Authorization': f'Bearer {self.token}'},
        )
        self.assertEqual(response.status_code, 201, response.text)
        entries = (await self.history())['entries']
        [child] = [e for e in entries if e['kind'] == 'child']
        self.assertIn('Quoted payload', child['text'])
        self.assertTrue(child['webhook'])

    async def test_moved_child_stays_in_history(self) -> None:
        helper_id = await self.make_agent('helper', name='Helper')
        await self.make_version({'subagents': [{'agent_id': helper_id}]})
        response = await self.client.post(
            '/harness/tickets/T-1/children',
            json={
                'agent_slug': 'helper',
                'title': 'Moved child',
                'description': 'Help out.',
            },
            headers={'Authorization': f'Bearer {self.token}'},
        )
        self.assertEqual(response.status_code, 201, response.text)
        short_id = response.json()['short_id']
        person = task_store.Actor('human', self.email, 'web')
        await self.store.set_parent(self.org, short_id, None, person)
        entries = (await self.history())['entries']
        [child] = [e for e in entries if e['kind'] == 'child']
        self.assertIn('Moved child', child['text'])

    async def test_byte_limit_keeps_the_newest(self) -> None:
        limit = len(b'Last comment.') + len(
            b'feedback request "Which branch?": answered\n'
            b'Answer: main\nConstraints: no force'
        )
        with mock.patch.object(harness_api, 'MAX_HISTORY_BYTES', limit):
            body = await self.history()
        self.assertEqual(body['cut'], 1)
        self.assertEqual(
            [e['kind'] for e in body['entries']], ['request', 'comment']
        )

    async def test_another_chain_is_refused(self) -> None:
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        response = await self.client.get(
            '/harness/tickets/T-2/history',
            headers={'Authorization': f'Bearer {self.token}'},
        )
        self.assertEqual(response.status_code, 403, response.text)


class RateLimitTests(RunnerTestCase):
    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        await self.graph.execute(
            'MATCH (a:Agent {{id: {id}}})'
            ' CREATE (v:AgentVersion {{id: {vid}, agent_id: {id}, n: 3,'
            ' snapshot: {snapshot}, created_by: "x"}})-[:VERSION_OF]->(a)'
            ' RETURN v.id AS id',
            {
                'id': self.agent_id,
                'vid': new_id(),
                'snapshot': json.dumps(
                    {
                        'tools': {
                            'gh.pr': {
                                'rate_limit': {'count': 2, 'per': 'hour'}
                            },
                            'gh.read': {},
                        }
                    }
                ),
            },
            ['id'],
        )
        self.act_as_user()
        await self.create_task()
        self.act_as(self.account)
        self.tokens: list[str] = []
        for _ in range(2):
            claim = await self.claim(await self.register())
            assert claim is not None
            self.tokens.append(claim['agent_token'])

    async def check(self, token: str, short_id: str, tool: str) -> typing.Any:
        response = await self.client.post(
            f'/harness/tickets/{short_id}/tool-calls/check',
            json={'tool_key': tool},
            headers={'Authorization': f'Bearer {token}'},
        )
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_limit_counts_across_runners(self) -> None:
        first = await self.check(self.tokens[0], 'T-1', 'gh.pr')
        second = await self.check(self.tokens[1], 'T-2', 'gh.pr')
        third = await self.check(self.tokens[0], 'T-1', 'gh.pr')
        self.assertEqual(
            [first['allowed'], second['allowed'], third['allowed']],
            [True, True, False],
        )
        self.assertEqual(second['count'], 2)
        self.assertEqual(third['reason'], 'rate_limited')
        self.assertEqual(third['limit'], 2)
        self.assertEqual(third['per'], 'hour')

    async def test_unlimited_and_unknown_tools(self) -> None:
        for _ in range(3):
            self.assertTrue(
                (await self.check(self.tokens[0], 'T-1', 'gh.read'))['allowed']
            )
        verdict = await self.check(self.tokens[0], 'T-1', 'gh.nope')
        self.assertFalse(verdict['allowed'])
        self.assertEqual(verdict['reason'], 'tool_not_configured')

    async def test_default_tool_without_a_tool_map_entry(self) -> None:
        tool = min(agent_tools.default_tools())
        verdict = await self.check(self.tokens[0], 'T-1', tool)
        self.assertTrue(verdict['allowed'])


class LargeEventTests(RunnerTestCase, ClickHouseTestCase):
    """A large tool result goes to ClickHouse as continuation events."""

    async def asyncSetUp(self) -> None:
        await super().asyncSetUp()
        self.runner = await self.register()
        claim = await self.claim(self.runner)
        assert claim is not None
        self.token: str = claim['agent_token']

    async def send(
        self, events: list[dict[str, typing.Any]]
    ) -> httpx.Response:
        return await self.as_agent(
            self.token, 'POST', 'T-1/events', {'events': events}
        )

    async def test_three_mib_result_lands_as_three_parts(self) -> None:
        part = 'x' * (ticket_harness.MAX_LARGE_PAYLOAD_BYTES - 200)
        events = [
            {
                'event_id': new_id(),
                'type': 'tool.called',
                'payload': {
                    'call_id': 'c-1',
                    'part': n,
                    'parts': 3,
                    'result': part,
                },
            }
            for n in (1, 2, 3)
        ]
        response = await self.send(events)
        self.assertEqual(response.status_code, 201, response.text)
        stored = await self.stored_events(self.task['id'])
        parts = [
            json.loads(row['payload'])
            for row in stored
            if row['type'] == 'tool.called'
        ]
        self.assertEqual([p['part'] for p in parts], [1, 2, 3])
        self.assertEqual(sum(len(p['result']) for p in parts), 3 * len(part))

    async def test_limits_and_continuation_rules(self) -> None:
        too_big = 'x' * ticket_harness.MAX_LARGE_PAYLOAD_BYTES
        response = await self.send(
            [{'event_id': new_id(), 'type': 'turn', 'payload': {'b': too_big}}]
        )
        self.assertEqual(response.status_code, 413, response.text)
        for payload in (
            {'call_id': 'c', 'part': 4, 'parts': 3},
            {'call_id': 'c', 'part': 0, 'parts': 3},
            {'part': 1, 'parts': 2},
            {'call_id': 'c', 'part': '1', 'parts': 2},
        ):
            with self.subTest(payload=payload):
                response = await self.send(
                    [
                        {
                            'event_id': new_id(),
                            'type': 'tool.called',
                            'payload': payload,
                        }
                    ]
                )
                self.assertEqual(response.status_code, 422, response.text)
        response = await self.send(
            [
                {
                    'event_id': new_id(),
                    'type': 'todos.updated',
                    'payload': {'call_id': 'c', 'part': 1, 'parts': 2},
                }
            ]
        )
        self.assertEqual(response.status_code, 422, response.text)


class PoolApiTests(RunnerTestCase):
    async def test_platform_admin_manages_pools(self) -> None:
        self.act_as_user()
        body = {
            'name': f'x-{self.org}',
            'labels': ['general', 'general'],
            'organizations': [self.org],
            'service_account': self.pool_account.slug,
        }
        response = await self.client.post('/harness/pools', json=body)
        self.assertEqual(response.status_code, 403, response.text)
        # A permission is not enough: an org admin could grant it.
        self.permissions.add('harness_pool:write')
        response = await self.client.post('/harness/pools', json=body)
        self.assertEqual(response.status_code, 403, response.text)
        self.user.is_admin = True
        response = await self.client.post('/harness/pools', json=body)
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['labels'], ['general'])
        self.assertEqual(response.json()['organizations'], [self.org])
        self.assertFalse(response.json()['exclusive'])
        response = await self.client.post('/harness/pools', json=body)
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.client.post(
            '/harness/pools',
            json={**body, 'name': 'y', 'organizations': ['?']},
        )
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.client.patch(
            f'/harness/pools/x-{self.org}', json={'labels': ['gpu']}
        )
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['labels'], ['gpu'])
        for exclusive in (True, False):
            response = await self.client.patch(
                f'/harness/pools/x-{self.org}', json={'exclusive': exclusive}
            )
            self.assertEqual(response.status_code, 200, response.text)
            self.assertIs(response.json()['exclusive'], exclusive)
        response = await self.client.post(
            '/harness/pools',
            json={**body, 'name': f'z-{self.org}', 'exclusive': True},
        )
        self.assertEqual(response.status_code, 201, response.text)
        self.assertTrue(response.json()['exclusive'])
        # A live runner holds the pool.
        await self.register(f'x-{self.org}')
        self.act_as_user()
        response = await self.client.delete(f'/harness/pools/x-{self.org}')
        self.assertEqual(response.status_code, 409, response.text)
        response = await self.client.delete(f'/harness/pools/{self.pool_name}')
        self.assertEqual(response.status_code, 204, response.text)

    async def test_members_see_only_pools_and_chains_of_their_org(
        self,
    ) -> None:
        other_pool = await self.make_pool([], [self.other_org], 'other')
        runner = await self.register()
        await self.claim(runner)
        self.act_as_user()
        response = await self.client.get(
            '/harness/pools', params={'organization': self.org}
        )
        self.assertEqual(response.status_code, 403, response.text)
        self.permissions.add('harness_pool:read')
        response = await self.client.get('/harness/pools')
        self.assertEqual(response.status_code, 422, response.text)
        response = await self.client.get(
            '/harness/pools', params={'organization': self.org}
        )
        self.assertEqual(response.status_code, 200, response.text)
        pools = {p['name']: p for p in response.json()}
        self.assertIn(self.pool_name, pools)
        self.assertNotIn(other_pool, pools)
        (item,) = [
            r
            for r in pools[self.pool_name]['runners']
            if r['id'] == runner['runner_id']
        ]
        self.assertEqual(item['state'], 'busy')
        self.assertEqual(item['chain']['short_id'], 'T-1')
        self.assertEqual(item['chain']['organization_slug'], self.org)
        self.assertIsNone(pools[self.pool_name]['service_account'])
        # A platform administrator needs no membership.
        self.user.is_admin = True
        response = await self.client.get(
            '/harness/pools', params={'organization': self.foreign_org}
        )
        self.assertEqual(response.status_code, 200, response.text)
        response = await self.client.get(
            '/harness/pools', params={'organization': 'no-such-org'}
        )
        self.assertEqual(response.status_code, 404, response.text)
        self.user.is_admin = False
        response = await self.client.get(
            '/harness/pools', params={'organization': self.foreign_org}
        )
        self.assertEqual(response.status_code, 403, response.text)

    async def test_members_do_not_see_other_orgs_of_a_pool(self) -> None:
        shared = await self.make_pool(
            ['general'], [self.org, self.other_org], 'shared'
        )
        own = await self.register(shared)
        self.assertIsNotNone(await self.claim(own))  # T-1 of org
        await self.make_agent(org=self.other_org)
        await self.make_default_model(self.other_org)
        self.act_as_user()
        response = await self.create_task(org=self.other_org)
        self.assertEqual(response.status_code, 201, response.text)
        foreign = await self.register(shared)
        claim = await self.claim(foreign)
        assert claim is not None
        self.assertEqual(claim['organization_slug'], self.other_org)
        self.act_as_user()
        self.permissions.add('harness_pool:read')
        response = await self.client.get(
            '/harness/pools', params={'organization': self.org}
        )
        self.assertEqual(response.status_code, 200, response.text)
        (pool,) = [p for p in response.json() if p['name'] == shared]
        self.assertEqual(pool['organizations'], [self.org])
        self.assertIsNone(pool['service_account'])
        runners = {r['id']: r for r in pool['runners']}
        self.assertEqual(runners[own['runner_id']]['instance'], 'pod-1')
        self.assertIsNotNone(runners[own['runner_id']]['chain'])
        hidden = runners[foreign['runner_id']]
        self.assertEqual(hidden['state'], 'busy')
        self.assertIsNone(hidden['chain'])
        self.assertIsNone(hidden['instance'])
        self.assertIsNone(hidden['image_version'])
        # A platform administrator sees everything.
        self.user.is_admin = True
        response = await self.client.get('/harness/pools')
        (pool,) = [p for p in response.json() if p['name'] == shared]
        self.assertEqual(
            pool['organizations'], sorted([self.org, self.other_org])
        )
        self.assertEqual(pool['service_account'], self.pool_account.slug)
