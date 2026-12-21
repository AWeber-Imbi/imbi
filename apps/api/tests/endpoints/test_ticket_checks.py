"""Tests for the checks that agents, workflows, and people report on a
ticket (D9)."""

import typing

import httpx

from apps.api.tests.endpoints import test_agent_task_harness
from imbi.api import models
from imbi.api.auth import permissions

CHECK = {
    'name': 'error-rate',
    'verdict': 'fail',
    'value': 4.2,
    'baseline': 0.3,
    'source': 'https://grafana.example.com/d/web',
    'sha': 'ABCDEF1',
    'environment': 'production',
}


class CheckTests(test_agent_task_harness.HarnessTestCase):
    """The service account of the agent reports checks on ``T-1``."""

    def act_as(self, account: models.ServiceAccount) -> None:
        """Authenticate as ``account``, with ``ticket:check``."""

        async def service_account() -> permissions.AuthContext:
            return permissions.AuthContext(
                service_account=account,
                auth_method='client_credentials',
                permissions={'ticket:check'},
            )

        self.test_app.dependency_overrides[permissions.get_current_user] = (
            service_account
        )

    async def report(
        self,
        body: typing.Any = None,
        short_id: str = 'T-1',
        org: str | None = None,
    ) -> httpx.Response:
        return await self.client.post(
            self.url(f'{short_id}/checks', org),
            json=CHECK if body is None else body,
        )

    async def test_it_writes_the_event(self) -> None:
        response = await self.report()
        self.assertEqual(response.status_code, 201, response.text)
        event = response.json()
        self.assertEqual(event['type'], 'check.reported')
        self.assertEqual(
            (event['actor_kind'], event['actor_id']),
            ('system', self.account.slug),
        )
        self.assertEqual(event['payload'], {**CHECK, 'sha': 'abcdef1'})
        self.assertEqual(
            (await self.events())[-1]['event_id'], event['event_id']
        )
        response = await self.report({'name': 'smoke', 'verdict': 'pass'})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(
            response.json()['payload'], {'name': 'smoke', 'verdict': 'pass'}
        )

    async def test_a_ticket_of_another_organization(self) -> None:
        self.act_as_user()
        response = await self.report(org=self.other_org)
        self.assertEqual(response.status_code, 404, response.text)
        response = await self.report(short_id='T-9')
        self.assertEqual(response.status_code, 404, response.text)

    async def test_the_payload(self) -> None:
        for body in (
            {'verdict': 'fail'},
            {'name': '', 'verdict': 'fail'},
            {'name': 'x' * 101, 'verdict': 'fail'},
            {'name': 'x', 'verdict': 'bad'},
            {'name': 'x', 'verdict': 'fail', 'sha': 'xyz1234'},
            {'name': 'x', 'verdict': 'fail', 'sha': 'abc'},
            {'name': 'x', 'verdict': 'fail', 'environment': 'Prod Env'},
            {'name': 'x', 'verdict': 'fail', 'value': 'v' * 201},
            {'name': 'x', 'verdict': 'fail', 'value': {'a': 1}},
            {'name': 'x', 'verdict': 'fail', 'source': 's' * 2001},
        ):
            with self.subTest(body=body):
                response = await self.report(body)
                self.assertEqual(response.status_code, 422, response.text)

    async def test_a_closed_ticket(self) -> None:
        """A deploy that closed the ticket can still fail its checks."""
        await self.as_user('POST', 'T-1/cancel')
        response = await self.report()
        self.assertEqual(response.status_code, 201, response.text)
