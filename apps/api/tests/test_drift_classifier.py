"""Tests for the drift classifier (ADR 0033)."""

from __future__ import annotations

import datetime
import typing
import unittest
from unittest import mock

import fastapi
import httpx

from imbi.api import drift, drift_classifier, settings
from imbi.common.plugins import base
from imbi.common.plugins import errors as plugin_errors

T0 = datetime.datetime(2026, 11, 28, 12, 0, tzinfo=datetime.UTC)
MERGE = 'a' * 40
BRANCH_1 = 'b' * 40
BRANCH_2 = 'c' * 40
DIRECT = 'd' * 40


def _commit(sha: str) -> base.Commit:
    return base.Commit(sha=sha, short_sha=sha[:7], message='m')


def _compare(*shas: str) -> base.CompareResult:
    return base.CompareResult(
        base_sha='0' * 40,
        head_sha=shas[-1],
        ahead=len(shas),
        behind=0,
        commits=[_commit(sha) for sha in shas],
        files=[base.CompareFile(path='README.md', patch='+docs')],
    )


def _answer(choice: str, probability: float) -> dict[str, typing.Any]:
    return {
        'model': 'jev-latest',
        'answers': {
            'classification': {
                'type': 'choice',
                'choice': choice,
                'probabilities': {choice: probability},
            }
        },
        'usage': {'input_tokens': 10},
    }


def _row(sha: str, minutes: int) -> dict[str, typing.Any]:
    return {
        'sha': sha,
        'message': f'commit {sha[:7]}',
        'pushed_at': T0 - datetime.timedelta(minutes=minutes),
    }


class ClassifyProjectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.config = settings.DriftClassifier(
            model='jev', min_probability=0.9
        )
        self.model = model = mock.Mock(
            model_type='decision',
            model_id='jev-latest',
            monthly_spend_cap=None,
        )
        model.provider = mock.Mock(
            slug='typesafe',
            driver='typesafe',
            base_url='https://api.typesafe.ai/v1',
            credentials_encrypted='x',
        )
        self.handler = mock.Mock()
        self.handler.compare = mock.AsyncMock()
        self.decide = mock.AsyncMock()
        self.publish = mock.AsyncMock()
        self.query = mock.AsyncMock(return_value=[])
        self.capability = mock.AsyncMock(
            return_value=(self.handler, mock.Mock(), {})
        )
        patches = [
            mock.patch.object(
                settings,
                'get_drift_classifier_settings',
                return_value=self.config,
            ),
            mock.patch.object(
                drift_classifier.clickhouse, 'query', self.query
            ),
            mock.patch(
                'imbi.api.endpoints.project_deployments.'
                'resolve_deployment_capability',
                self.capability,
            ),
            mock.patch(
                'imbi.api.endpoints._helpers.lookup_project_organization_id',
                mock.AsyncMock(return_value='org-1'),
            ),
            mock.patch.object(
                drift_classifier.llm_resolve,
                'resolve_model',
                mock.AsyncMock(return_value=mock.Mock(model=model)),
            ),
            mock.patch.object(
                drift_classifier.llm_resolve.encryption,
                'decrypt_config_value',
                return_value='key',
            ),
            mock.patch.object(
                drift_classifier.typesafe, 'decide', self.decide
            ),
            mock.patch.object(
                drift_classifier.spend, 'record_decision', mock.AsyncMock()
            ),
            mock.patch.object(drift.iggy, 'publish_rows', self.publish),
        ]
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    async def classify(self) -> int | None:
        return await drift_classifier.classify_project(
            mock.Mock(), org_slug='org', project_id='p1', recent=False
        )

    def written(self) -> dict[str, dict[str, typing.Any]]:
        rows: dict[str, dict[str, typing.Any]] = {}
        for call in self.publish.await_args_list:
            self.assertEqual(drift.VERDICT_TABLE, call.args[0])
            for row in call.args[2]:
                rows[row['sha']] = row
        return rows

    async def test_off_without_a_model(self) -> None:
        self.config.model = ''
        self.assertIsNone(await self.classify())
        self.query.assert_not_awaited()

    async def test_merge_commit_answers_its_branch_commits(self) -> None:
        self.query.return_value = [
            _row(MERGE, 1),
            _row(BRANCH_1, 2),
            _row(BRANCH_2, 3),
            _row(DIRECT, 10),
        ]
        self.handler.compare.side_effect = [
            _compare(BRANCH_1, BRANCH_2, MERGE),
            _compare(DIRECT),
        ]
        self.decide.side_effect = [
            _answer('ecosystem', 0.97),
            _answer('application', 0.99),
        ]

        self.assertEqual(4, await self.classify())

        self.assertEqual(2, self.handler.compare.await_count)
        first = self.handler.compare.await_args_list[0].kwargs
        self.assertEqual((f'{MERGE}^', MERGE), (first['base'], first['head']))
        rows = self.written()
        self.assertEqual(
            {MERGE: False, BRANCH_1: False, BRANCH_2: False, DIRECT: True},
            {sha: row['drift_detected'] for sha, row in rows.items()},
        )
        self.assertEqual(
            {'classifier'}, {row['source'] for row in rows.values()}
        )
        # Stamped older than any note, so every CI note outranks it.
        self.assertEqual(
            drift_classifier.CLASSIFIER_RECORDED_AT,
            rows[BRANCH_1]['recorded_at'],
        )
        state = self.decide.await_args_list[0].args[3]
        self.assertEqual('commit aaaaaaa', state['message'])
        self.assertEqual('README.md', state['files'][0]['path'])

    async def test_ecosystem_below_the_threshold_stays_drifted(self) -> None:
        self.query.return_value = [_row(DIRECT, 1)]
        self.handler.compare.return_value = _compare(DIRECT)
        self.decide.return_value = _answer('ecosystem', 0.89)

        await self.classify()

        self.assertIs(True, self.written()[DIRECT]['drift_detected'])

    async def test_an_uncomparable_commit_is_recorded_as_drift(self) -> None:
        self.query.return_value = [_row(MERGE, 1), _row(DIRECT, 2)]
        request = httpx.Request('GET', 'https://example.com')
        self.handler.compare.side_effect = [
            httpx.HTTPStatusError(
                'no parent',
                request=request,
                response=httpx.Response(422, request=request),
            ),
            _compare(DIRECT),
        ]
        self.decide.return_value = _answer('ecosystem', 0.95)

        self.assertEqual(2, await self.classify())

        self.assertEqual(
            {MERGE: True, DIRECT: False},
            {
                sha: row['drift_detected']
                for sha, row in self.written().items()
            },
        )

    async def test_a_truncated_file_list_is_never_cleared(self) -> None:
        self.query.return_value = [_row(DIRECT, 1)]
        result = _compare(DIRECT)
        result.files_truncated = True
        self.handler.compare.return_value = result

        await self.classify()

        self.decide.assert_not_awaited()
        self.assertIs(True, self.written()[DIRECT]['drift_detected'])

    async def test_a_runtime_path_is_never_cleared(self) -> None:
        # The allowlist, not the model, decides: text planted in a
        # commit message cannot clear a change to runtime code.
        self.query.return_value = [_row(DIRECT, 1)]
        result = _compare(DIRECT)
        result.files.append(base.CompareFile(path='src/app.py', patch='+x'))
        self.handler.compare.return_value = result

        await self.classify()

        self.decide.assert_not_awaited()
        self.assertIs(True, self.written()[DIRECT]['drift_detected'])

    async def test_a_rename_out_of_runtime_code_is_never_cleared(
        self,
    ) -> None:
        self.query.return_value = [_row(DIRECT, 1)]
        result = _compare(DIRECT)
        result.files = [
            base.CompareFile(
                path='docs/app.py',
                previous_path='src/app.py',
                status='renamed',
            )
        ]
        self.handler.compare.return_value = result

        await self.classify()

        self.decide.assert_not_awaited()
        self.assertIs(True, self.written()[DIRECT]['drift_detected'])

    async def test_a_cut_diff_is_never_cleared(self) -> None:
        self.query.return_value = [_row(DIRECT, 1)]
        result = _compare(DIRECT)
        result.files = [
            base.CompareFile(
                path='README.md',
                patch='x' * (drift_classifier.MAX_PATCH_CHARS + 1),
            )
        ]
        self.handler.compare.return_value = result

        await self.classify()

        self.decide.assert_not_awaited()
        self.assertIs(True, self.written()[DIRECT]['drift_detected'])

    async def test_the_spend_cap_stops_the_run(self) -> None:
        self.model.monthly_spend_cap = 1
        self.query.return_value = [_row(DIRECT, 1)]
        self.handler.compare.return_value = _compare(DIRECT)
        with mock.patch.object(
            drift_classifier, '_over_cap', mock.AsyncMock(return_value=True)
        ):
            self.assertEqual(0, await self.classify())

        self.decide.assert_not_awaited()

    async def test_no_deployment_capability_is_nothing_to_ask(self) -> None:
        self.query.return_value = [_row(DIRECT, 1)]
        self.capability.side_effect = fastapi.HTTPException(status_code=404)

        self.assertIsNone(await self.classify())
        self.decide.assert_not_awaited()

    async def test_a_window_bounds_the_candidates(self) -> None:
        await drift_classifier.classify_project(
            mock.Mock(), org_slug='org', project_id='p1', recent=True
        )
        sql, params = self.query.await_args.args
        self.assertIn('c.pushed_at >= {since:DateTime64(3)}', sql)
        self.assertIn('since', params)

    async def test_a_rate_limit_keeps_the_answers_already_paid_for(
        self,
    ) -> None:
        self.query.return_value = [_row(MERGE, 1), _row(DIRECT, 2)]
        self.handler.compare.side_effect = [
            _compare(MERGE),
            plugin_errors.PluginRateLimited(retry_at=0.0),
        ]
        self.decide.return_value = _answer('ecosystem', 0.95)

        with self.assertRaises(plugin_errors.PluginRateLimited):
            await self.classify()

        self.publish.assert_awaited_once()
        self.assertEqual({MERGE}, set(self.written()))


class IsCleanTests(unittest.TestCase):
    def test_threshold(self) -> None:
        answer = _answer('ecosystem', 0.9)['answers']['classification']
        self.assertTrue(drift_classifier.is_clean(answer, 0.9))
        self.assertFalse(drift_classifier.is_clean(answer, 0.91))

    def test_application_is_never_clean(self) -> None:
        answer = _answer('application', 1.0)['answers']['classification']
        self.assertFalse(drift_classifier.is_clean(answer, 0.0))

    def test_missing_probability_is_not_clean(self) -> None:
        self.assertFalse(
            drift_classifier.is_clean({'choice': 'ecosystem'}, 0.5)
        )

    def test_malformed_containers_are_not_clean(self) -> None:
        self.assertFalse(
            drift_classifier.is_clean(
                {'choice': 'ecosystem', 'probabilities': None}, 0.0
            )
        )
        self.assertFalse(drift_classifier.is_clean(None, 0.0))

    def test_out_of_range_probability_is_not_clean(self) -> None:
        for value in (2, -0.1, float('inf'), float('nan')):
            answer = {
                'choice': 'ecosystem',
                'probabilities': {'ecosystem': value},
            }
            self.assertFalse(drift_classifier.is_clean(answer, 0.0), value)


class ChangeStateTests(unittest.TestCase):
    def test_patches_are_capped_but_every_file_is_listed(self) -> None:
        big = 'x' * (drift_classifier.MAX_PATCH_CHARS + 10)
        result = _compare(DIRECT)
        result.files = [
            base.CompareFile(path=f'f{i}.py', patch=big) for i in range(20)
        ]

        state, complete = drift_classifier.change_state('msg', result)

        self.assertFalse(complete)
        self.assertEqual(20, len(state['files']))
        total = sum(len(f['patch']) for f in state['files'])
        self.assertEqual(drift_classifier.MAX_TOTAL_PATCH_CHARS, total)
        self.assertEqual(
            drift_classifier.MAX_PATCH_CHARS, len(state['files'][0]['patch'])
        )

    def test_a_whole_diff_is_complete(self) -> None:
        _state, complete = drift_classifier.change_state(
            'msg', _compare(DIRECT)
        )
        self.assertTrue(complete)

    def test_changed_lines_with_no_patch_are_incomplete(self) -> None:
        result = _compare(DIRECT)
        result.files = [base.CompareFile(path='big.md', additions=5000)]
        _state, complete = drift_classifier.change_state('msg', result)
        self.assertFalse(complete)


class NonRuntimeTests(unittest.TestCase):
    def test_allowlisted_paths(self) -> None:
        for path in (
            'README.md',
            'docs/guide/index.md',
            '.github/workflows/ci.yml',
            'tests/test_app.py',
            'src/pkg/tests/conftest.py',
            'acceptance/playwright/config.json',
            'ui/src/App.test.tsx',
            'CODEOWNERS',
        ):
            with self.subTest(path=path):
                self.assertTrue(drift_classifier.is_non_runtime(path))

    def test_runtime_paths(self) -> None:
        for path in (
            'src/app.py',
            'pyproject.toml',
            'requirements.txt',
            'Dockerfile',
            'terraform/main.tf',
            'ui/src/App.tsx',
            # ``*`` never crosses ``/``:
            'test_utils/app.py',
            'src/a.spec.b/main.py',
            'src/docs/app.py',
        ):
            with self.subTest(path=path):
                self.assertFalse(drift_classifier.is_non_runtime(path))
