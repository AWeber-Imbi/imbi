import datetime
import typing
import unittest
from unittest import mock

from imbi.common import deployments, models
from imbi.common.scoring import engine
from imbi.common.scoring import models as scoring_models


def _project() -> models.Project:
    org = models.Organization(name='Org', slug='org')
    team = models.Team(name='Team', slug='team', organization=org)
    return models.Project(
        id='proj-id',
        name='P',
        slug='p',
        team=team,
    )


def _stub_policy() -> scoring_models.AttributePolicy:
    return scoring_models.AttributePolicy(
        name='p',
        slug='p',
        attribute_name='lang',
        weight=10,
        value_score_map={'py': 100},
    )


class ComputeScoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_no_policies_returns_none(self) -> None:
        project = _project()
        graph = mock.AsyncMock()
        graph.match.return_value = [project]
        with mock.patch(
            'imbi.common.scoring.engine.policies.applicable_policies',
            new=mock.AsyncMock(return_value=([], models.Project)),
        ):
            score, breakdown = await engine.compute_score(graph, 'proj-id')
        self.assertIsNone(score)
        self.assertEqual([], breakdown.attribute_contributions)

    async def test_floor_at_zero(self) -> None:
        project = _project()
        graph = mock.AsyncMock()
        graph.match.return_value = [project]
        with mock.patch(
            'imbi.common.scoring.engine.policies.applicable_policies',
            new=mock.AsyncMock(
                return_value=([_stub_policy()], models.Project)
            ),
        ):
            with mock.patch(
                'imbi.common.scoring.engine.attribute.compute_base_score',
                return_value=(-25.0, []),
            ):
                score, breakdown = await engine.compute_score(graph, 'proj-id')
        self.assertEqual(0.0, score)
        self.assertEqual(-25.0, breakdown.unfloored_total)
        self.assertEqual(-25.0, breakdown.base_score)

    async def test_breakdown_shape(self) -> None:
        project = _project()
        graph = mock.AsyncMock()
        graph.match.return_value = [project]
        contribs = [
            scoring_models.AttributeContribution(
                policy_slug='a',
                attribute_name='lang',
                value='py',
                mapped_score=100.0,
                weight=50,
                weighted_contribution=100.0,
            ),
            scoring_models.AttributeContribution(
                policy_slug='b',
                attribute_name='cov',
                value=None,
                mapped_score=0.0,
                weight=10,
                weighted_contribution=0.0,
            ),
        ]
        with mock.patch(
            'imbi.common.scoring.engine.policies.applicable_policies',
            new=mock.AsyncMock(
                return_value=([_stub_policy()], models.Project)
            ),
        ):
            with mock.patch(
                'imbi.common.scoring.engine.attribute.compute_base_score',
                return_value=(83.3, contribs),
            ):
                score, breakdown = await engine.compute_score(graph, 'proj-id')
        self.assertEqual(83.3, score)
        self.assertEqual(2, len(breakdown.attribute_contributions))
        self.assertIsNone(breakdown.attribute_contributions[1].value)

    async def test_missing_project_raises(self) -> None:
        graph = mock.AsyncMock()
        graph.match.return_value = []
        with self.assertRaises(ValueError):
            await engine.compute_score(graph, 'nope')

    async def test_deployment_policy_triggers_status_load(self) -> None:
        project = _project()
        graph = mock.AsyncMock()
        graph.match.side_effect = [[project], [project]]
        policy = scoring_models.DeploymentStatusPolicy(
            name='prod',
            slug='prod',
            environment_slug='production',
            weight=50,
        )
        with mock.patch(
            'imbi.common.scoring.engine.policies.applicable_policies',
            new=mock.AsyncMock(return_value=([policy], models.Project)),
        ):
            with mock.patch(
                'imbi.common.scoring.engine._load_deployment_statuses',
                new=mock.AsyncMock(return_value={'production': 'failed'}),
            ) as load_mock:
                score, _ = await engine.compute_score(graph, 'proj-id')
        load_mock.assert_awaited_once()
        self.assertEqual(0.0, score)

    async def test_condition_policy_triggers_neighbour_load(self) -> None:
        project = _project()
        graph = mock.AsyncMock()
        graph.match.side_effect = [[project], [project]]
        policy = scoring_models.ConditionPolicy(
            name='no deprecated deps',
            slug='no-deprecated-deps',
            weight=50,
            condition={
                'relationship': {
                    'quantifier': 'none',
                    'where': {
                        'attribute': 'deprecated',
                        'op': 'eq',
                        'value': True,
                    },
                }
            },
        )
        with mock.patch(
            'imbi.common.scoring.engine.policies.applicable_policies',
            new=mock.AsyncMock(return_value=([policy], models.Project)),
        ):
            with mock.patch(
                'imbi.common.scoring.engine._load_dependency_neighbours',
                new=mock.AsyncMock(return_value=[{'deprecated': True}]),
            ) as load_mock:
                score, _ = await engine.compute_score(graph, 'proj-id')
        load_mock.assert_awaited_once()
        self.assertEqual(0.0, score)

    async def test_edge_attribute_policy_triggers_edge_load(self) -> None:
        project = _project()
        graph = mock.AsyncMock()
        graph.match.side_effect = [[project], [project]]
        policy = scoring_models.EdgeAttributePolicy(
            name='url',
            slug='url',
            attribute_name='url',
            weight=50,
        )
        with mock.patch(
            'imbi.common.scoring.engine.policies.applicable_policies',
            new=mock.AsyncMock(return_value=([policy], models.Project)),
        ):
            with mock.patch(
                'imbi.common.scoring.engine._load_environment_edges',
                new=mock.AsyncMock(return_value={'production': {}}),
            ) as load_mock:
                score, _ = await engine.compute_score(graph, 'proj-id')
        load_mock.assert_awaited_once()
        self.assertEqual(0.0, score)

    async def test_extended_model_used_for_attribute_lookup(self) -> None:
        """Reload project with extended model so blueprint attrs are set."""

        class _Extended(models.Project):
            lang: str | None = None

        project = _project()
        extended = _Extended.model_construct(
            id='proj-id', name='P', slug='p', team=project.team, lang='py'
        )
        graph = mock.AsyncMock()
        graph.match.side_effect = [[project], [extended]]
        with mock.patch(
            'imbi.common.scoring.engine.policies.applicable_policies',
            new=mock.AsyncMock(return_value=([_stub_policy()], _Extended)),
        ):
            captured: list[object] = []
            orig = engine.attribute.compute_base_score

            def _capture(proj, pols, *args):
                captured.append(proj)
                return orig(proj, pols, *args)

            with mock.patch(
                'imbi.common.scoring.engine.attribute.compute_base_score',
                side_effect=_capture,
            ):
                await engine.compute_score(graph, 'proj-id')

        self.assertIsInstance(captured[0], _Extended)
        self.assertIs(_Extended, graph.match.call_args_list[1].args[0])


class LoadDeploymentStatusesTests(unittest.IsolatedAsyncioTestCase):
    async def test_latest_per_environment(self) -> None:
        def _entry(slug: str, status: str) -> deployments.ProjectDeployment:
            return deployments.ProjectDeployment(
                'proj-id',
                {'slug': slug},
                None,
                models.DeploymentEvent(
                    timestamp=datetime.datetime(
                        2026, 6, 1, tzinfo=datetime.UTC
                    ),
                    status=typing.cast('typing.Any', status),
                ),
            )

        reader = mock.AsyncMock(
            return_value=[
                _entry('production', 'failed'),
                _entry('staging', 'success'),
            ]
        )
        with mock.patch.object(
            deployments, 'latest_deployments_by_project', reader
        ):
            result = await engine._load_deployment_statuses(
                mock.AsyncMock(), 'proj-id'
            )
        self.assertEqual(
            {'production': 'failed', 'staging': 'success'}, result
        )
        self.assertEqual(['proj-id'], reader.await_args.args[1])


class LoadDependencyNeighboursTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_property_maps(self) -> None:
        graph = mock.AsyncMock()
        graph.execute.return_value = [
            {'n': '{"id": "a", "deprecated": true}::vertex'},
            {'n': '{"id": "b", "deprecated": false}::vertex'},
        ]
        result = await engine._load_dependency_neighbours(graph, 'proj-id')
        self.assertEqual(
            [
                {'id': 'a', 'deprecated': True},
                {'id': 'b', 'deprecated': False},
            ],
            result,
        )

    async def test_skips_non_dict_rows(self) -> None:
        graph = mock.AsyncMock()
        graph.execute.return_value = [{'n': None}]
        result = await engine._load_dependency_neighbours(graph, 'proj-id')
        self.assertEqual([], result)


class LoadEnvironmentEdgesTests(unittest.IsolatedAsyncioTestCase):
    async def test_returns_edge_properties_by_slug(self) -> None:
        graph = mock.AsyncMock()
        graph.execute.return_value = [
            {'slug': '"production"', 'props': '{"url": "https://x"}'},
            {'slug': '"staging"', 'props': None},
        ]
        result = await engine._load_environment_edges(graph, 'proj-id')
        self.assertEqual(
            {'production': {'url': 'https://x'}, 'staging': {}}, result
        )
