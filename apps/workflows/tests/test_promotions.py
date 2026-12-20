"""Tests for the loop that ships the promotions of processes (ADR 0039)."""

import datetime
import typing
import unittest
import uuid
from unittest import mock

from imbi.workflows import executors, promotions, settings

CLAIM = {
    'id': str(uuid.uuid4()),
    'claim': str(uuid.uuid4()),
    'organization_id': 'org',
    'project_id': 'web',
    'from_environment': 'staging',
    'to_environment': 'production',
    'sha': 'a' * 40,
    'attempt': 2,
    'state': {'tag': '1.2.0'},
}


def output(status: str, error: str | None = None) -> executors.Outcome:
    return executors.Outcome(output={'status': status, 'error': error})


class ResultTestCase(unittest.TestCase):
    def test_each_outcome(self) -> None:
        at = datetime.datetime(2026, 12, 19, tzinfo=datetime.UTC)
        self.assertEqual(
            promotions.result(
                executors.Outcome(resume_at=at, state={'tag': '1.2.0'})
            ),
            {
                'status': 'running',
                'state': {'tag': '1.2.0'},
                'resume_at': at.isoformat(),
            },
        )
        self.assertEqual(
            promotions.result(output('success'))['status'], 'succeeded'
        )
        refused = promotions.result(output('refused', 'tag_exists: 1.2.0'))
        self.assertEqual(
            (refused['status'], refused['reason']),
            ('refused', 'tag_exists: 1.2.0'),
        )
        self.assertEqual(
            promotions.result(output('failed', 'deployment_failed'))['status'],
            'failed',
        )


class PromoterTestCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.api = mock.Mock()
        self.sent: list[tuple[str, str, typing.Any]] = []

        async def request(
            method: str, path: str, *, json: typing.Any = None
        ) -> dict[str, typing.Any]:
            self.sent.append((method, path, json))
            return dict(CLAIM) if path == '/promotions/claims' else {}

        self.api.request = mock.AsyncMock(side_effect=request)
        self.steps = mock.Mock()
        self.steps.run = mock.AsyncMock(return_value=output('success'))
        self.promoter = promotions.Promoter(
            self.api, self.steps, settings.Workflows()
        )

    async def test_it_calls_the_release_step(self) -> None:
        self.assertTrue(await self.promoter.once())
        call: executors.Call = self.steps.run.await_args.args[0]
        self.assertEqual(call.node.type, 'release')
        self.assertEqual(
            call.params,
            {
                'project_id': 'web',
                'from_environment': 'staging',
                'environment': 'production',
                'commit': 'a' * 40,
            },
        )
        self.assertEqual(call.state, {'tag': '1.2.0'})
        self.assertEqual(call.idempotency_key, f'promotion:{CLAIM["id"]}:2')
        method, path, body = self.sent[-1]
        self.assertEqual(
            (method, path),
            (
                'POST',
                f'/promotions/{CLAIM["id"]}/claims/{CLAIM["claim"]}/result',
            ),
        )
        self.assertEqual(body['status'], 'succeeded')

    async def test_nothing_due(self) -> None:
        self.api.request = mock.AsyncMock(return_value={})
        self.assertFalse(await self.promoter.once())
        self.steps.run.assert_not_awaited()

    async def test_errors_of_the_step(self) -> None:
        self.steps.run.side_effect = executors.StepError(
            'http_502', retry=True
        )
        await self.promoter.once()
        body = self.sent[-1][2]
        self.assertEqual(
            (body['status'], body['state']), ('running', {'tag': '1.2.0'})
        )
        self.steps.run.side_effect = executors.StepError(
            'outcome_unknown', retry=False
        )
        await self.promoter.once()
        # The step reports a refusal as its output: this outcome is not
        # known, so the promotion is not tried again.
        self.assertEqual(
            self.sent[-1][2],
            {'status': 'failed', 'reason': 'outcome_unknown'},
        )
