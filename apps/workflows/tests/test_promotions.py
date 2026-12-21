"""Tests for the loop that ships the promotions of processes (ADR 0039)."""

import datetime
import typing
import unittest
import uuid
from unittest import mock

import pydantic

from imbi.common.workflows.registry import release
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
    'kind': 'promote',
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
        # A failed deployment has no error in its output.
        failed = promotions.result(
            executors.Outcome(
                output={'deployment_id': 'r1', 'status': 'failure'},
                failed=True,
            )
        )
        self.assertEqual(
            (failed['status'], failed['reason']), ('failed', 'failure')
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

    async def test_a_rollback_calls_the_rollback_step(self) -> None:
        claim = {**CLAIM, 'kind': 'rollback', 'state': {}}
        self.api.request = mock.AsyncMock(
            side_effect=lambda _, path, **__: (
                claim if path == '/promotions/claims' else {}
            )
        )
        self.assertTrue(await self.promoter.once())
        call: executors.Call = self.steps.run.await_args.args[0]
        self.assertEqual(call.node.type, 'rollback')
        self.assertEqual(
            call.params,
            {
                'project_id': 'web',
                'environment': 'production',
                'target': 'last_healthy',
                'avoid_commit': 'a' * 40,
            },
        )
        self.assertEqual(call.idempotency_key, f'promotion:{CLAIM["id"]}:2')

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


SHA = 'a' * 40


class ReleaseOnlyTestCase(unittest.IsolatedAsyncioTestCase):
    """With no environments, the release step only cuts the release."""

    async def asyncSetUp(self) -> None:
        self.cuts: list[dict[str, typing.Any]] = []
        self.cut: dict[str, typing.Any] | executors.StepError = {
            'tag': '1.5.0'
        }
        self.paths: list[str] = []
        self.status: dict[str, typing.Any] = {}

        async def request(
            method: str,
            path: str,
            *,
            json: typing.Any = None,
            headers: typing.Any = None,
        ) -> dict[str, typing.Any]:
            self.paths.append(path)
            if '/commits/' in path:
                return {'sha': SHA}
            if path.endswith('/release-drift'):
                return {'latest_tag': '1.4.0'}
            if path.endswith('/draft-release-notes'):
                return {
                    'version': '1.5.0',
                    'notes_markdown': '- Add things',
                    'degraded': False,
                }
            if '/promote-status' in path:
                return self.status
            if path.endswith('/releases/cut'):
                self.cuts.append(json)
                if isinstance(self.cut, executors.StepError):
                    raise self.cut
                return self.cut
            raise AssertionError(path)

        api = mock.Mock()
        api.request = mock.AsyncMock(side_effect=request)
        db = mock.Mock()
        # The slug of the organization; no tags.
        db.execute = mock.AsyncMock(
            side_effect=lambda _, __, columns: [{'slug': 'acme'}]
            if columns == ['slug']
            else []
        )
        self.steps = executors.Executors(
            api, db, settings.Workflows(), mock.Mock()
        )
        self.call = executors.Call(
            organization_id='org',
            workflow_slug=promotions.SLUG,
            run_id=uuid.uuid4(),
            node=promotions._NODES['promote'],  # pyright: ignore[reportPrivateUsage]
            params={
                'project_id': 'lib',
                'from_environment': '',
                'environment': '',
                'commit': SHA,
            },
            state={},
            idempotency_key='promotion:x:1',
        )

    async def run_twice(self) -> executors.Outcome:
        chosen = await self.steps.run(self.call)
        self.assertIsNotNone(chosen.resume_at)
        self.call.state = chosen.state or {}
        return await self.steps.run(self.call)

    async def test_it_cuts_the_release(self) -> None:
        outcome = await self.run_twice()
        self.assertEqual(promotions.result(outcome)['status'], 'succeeded')
        self.assertEqual(
            outcome.output,
            {
                'deployment_id': '',
                'deployment_run_id': None,
                'status': 'success',
                'tag': '1.5.0',
                'release_notes': '- Add things',
                'degraded': False,
                'error': None,
            },
        )
        self.assertEqual(
            self.cuts,
            [
                {
                    'committish': SHA,
                    'tag': '1.5.0',
                    'release_notes_markdown': '- Add things',
                }
            ],
        )
        # No promote and no deployments.
        self.assertFalse(any(p.endswith('/deployments') for p in self.paths))
        # A retry sends the same tag.
        await self.steps.run(self.call)
        self.assertEqual([c['tag'] for c in self.cuts], ['1.5.0', '1.5.0'])

    async def test_a_refusal(self) -> None:
        self.cut = executors.StepError(
            'http_400', retry=False, detail='Release tag does not match'
        )
        outcome = await self.run_twice()
        found = promotions.result(outcome)
        self.assertEqual(
            (found['status'], found['reason']),
            ('refused', 'Release tag does not match'),
        )

    async def test_a_release_workflow_builds(self) -> None:
        self.cut = {
            'tag': '1.5.0',
            'phase': 'building',
            'artifact_run_id': 'a1',
        }
        outcome = await self.run_twice()
        self.assertIsNotNone(outcome.resume_at)
        self.assertEqual(outcome.state['artifact_run_id'], 'a1')

    async def test_a_build_reads_the_status_of_its_tag(self) -> None:
        self.cut = {
            'tag': '1.5.0',
            'phase': 'building',
            'artifact_run_id': 'a1',
        }
        self.status = {
            'status': 'success',
            'tag': '1.5.0',
            'artifact_run_id': 'a1',
        }
        self.call.state = (await self.run_twice()).state or {}
        outcome = await self.steps.run(self.call)
        self.assertEqual(promotions.result(outcome)['status'], 'succeeded')
        self.assertIn('promote-status?tag=1.5.0', self.paths[-1])

    def test_both_environments_or_neither(self) -> None:
        params = {'project_id': 'lib', 'commit': SHA}
        release.Params.model_validate(params)
        release.Params.model_validate(
            {**params, 'from_environment': 'a', 'environment': 'b'}
        )
        with self.assertRaises(pydantic.ValidationError):
            release.Params.model_validate({**params, 'environment': 'b'})


class EarlierReleaseTestCase(unittest.IsolatedAsyncioTestCase):
    """A rollback never picks a release of the commit that failed."""

    async def test_a_healed_release_of_the_failed_commit(self) -> None:
        db = mock.Mock()
        db.execute = mock.AsyncMock(
            return_value=[
                {
                    'tag': '1.0.0',
                    'committish': 'aaaaaaa',
                    'promoted_committish': None,
                    'status': 'success',
                    'at': '2026-01-01',
                },
                # The tag now names bbbbbbb; it was cut at the failed one.
                {
                    'tag': '1.1.0',
                    'committish': 'bbbbbbb',
                    'promoted_committish': 'ccccccc',
                    'status': 'success',
                    'at': '2026-02-01',
                },
                {
                    'tag': '1.2.0',
                    'committish': 'ddddddd',
                    'promoted_committish': None,
                    'status': 'failure',
                    'at': '2026-03-01',
                },
            ]
        )
        steps = executors.Executors(
            mock.Mock(), db, settings.Workflows(), mock.Mock()
        )
        self.assertEqual(
            await steps._earlier_release(  # pyright: ignore[reportPrivateUsage]
                'org', 'web', 'production', 'last_healthy', 'c' * 40
            ),
            '1.0.0',
        )
