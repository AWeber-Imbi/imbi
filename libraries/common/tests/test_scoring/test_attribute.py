import datetime
import types
import unittest

from imbi.common.scoring import attribute, models


def _policy(
    *,
    slug: str,
    attribute_name: str,
    weight: int,
    value_score_map: dict[str, int] | None = None,
    range_score_map: dict[str, int] | None = None,
) -> models.AttributePolicy:
    return models.AttributePolicy(
        name=slug,
        slug=slug,
        attribute_name=attribute_name,
        weight=weight,
        value_score_map=value_score_map,
        range_score_map=range_score_map,
    )


class ComputeBaseScoreTests(unittest.TestCase):
    def test_no_policies_returns_100(self) -> None:
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(programming_language='Python 3.12'),
            [],
        )
        self.assertEqual(100.0, score)
        self.assertEqual([], contribs)

    def test_weighted_average(self) -> None:
        policies = [
            _policy(
                slug='a',
                attribute_name='lang',
                weight=50,
                value_score_map={'py': 100},
            ),
            _policy(
                slug='b',
                attribute_name='cov',
                weight=10,
                range_score_map={'0..100': 50},
            ),
        ]
        proj = types.SimpleNamespace(lang='py', cov=42)
        score, contribs = attribute.compute_base_score(proj, policies)
        # (100*50 + 50*10) / 60 = 91.666...
        self.assertAlmostEqual(91.6666, score, places=3)
        self.assertEqual(2, len(contribs))

    def test_missing_value_contributes_zero(self) -> None:
        policy = _policy(
            slug='a',
            attribute_name='lang',
            weight=10,
            value_score_map={'py': 100},
        )
        proj = types.SimpleNamespace(lang=None)
        score, contribs = attribute.compute_base_score(proj, [policy])
        self.assertEqual(0.0, score)
        self.assertEqual(0.0, contribs[0].mapped_score)
        self.assertIsNone(contribs[0].value)

    def test_unmapped_value_contributes_zero(self) -> None:
        policy = _policy(
            slug='a',
            attribute_name='lang',
            weight=10,
            value_score_map={'py': 100},
        )
        proj = types.SimpleNamespace(lang='ruby')
        score, contribs = attribute.compute_base_score(proj, [policy])
        self.assertEqual(0.0, score)
        self.assertEqual('ruby', contribs[0].value)
        self.assertEqual(0.0, contribs[0].mapped_score)

    def test_multiple_policies_same_field(self) -> None:
        policies = [
            _policy(
                slug='global',
                attribute_name='lang',
                weight=10,
                value_score_map={'py': 100},
            ),
            _policy(
                slug='team',
                attribute_name='lang',
                weight=40,
                value_score_map={'py': 50},
            ),
        ]
        proj = types.SimpleNamespace(lang='py')
        score, contribs = attribute.compute_base_score(proj, policies)
        # (100*10 + 50*40) / 50 = 60
        self.assertEqual(60.0, score)
        self.assertEqual(2, len(contribs))

    def test_dict_project(self) -> None:
        policy = _policy(
            slug='a',
            attribute_name='lang',
            weight=10,
            value_score_map={'py': 100},
        )
        score, _ = attribute.compute_base_score({'lang': 'py'}, [policy])
        self.assertEqual(100.0, score)

    def test_presence_policy_present(self) -> None:
        policy = models.PresencePolicy(
            name='desc',
            slug='desc',
            attribute_name='description',
            weight=20,
        )
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(description='a project'),
            [policy],
        )
        self.assertEqual(100.0, score)
        self.assertEqual('presence', contribs[0].category)
        self.assertEqual('description', contribs[0].attribute_name)

    def test_presence_policy_missing(self) -> None:
        policy = models.PresencePolicy(
            name='desc',
            slug='desc',
            attribute_name='description',
            weight=20,
        )
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(description=''),
            [policy],
        )
        self.assertEqual(0.0, score)
        self.assertEqual('', contribs[0].value)

    def test_link_presence_present(self) -> None:
        policy = models.LinkPresencePolicy(
            name='source link',
            slug='source-link',
            link_slug='source-code',
            weight=20,
        )
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(
                links={'source-code': 'https://example.com/repo'}
            ),
            [policy],
        )
        self.assertEqual(100.0, score)
        self.assertEqual('link_presence', contribs[0].category)
        self.assertEqual('source-code', contribs[0].link_slug)
        self.assertEqual('https://example.com/repo', contribs[0].value)

    def test_link_presence_missing(self) -> None:
        policy = models.LinkPresencePolicy(
            name='source link',
            slug='source-link',
            link_slug='source-code',
            weight=20,
        )
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(links={}),
            [policy],
        )
        self.assertEqual(0.0, score)

    def test_link_presence_links_as_json_string(self) -> None:
        """model_construct fallback leaves links as a JSON string; scoring
        must still detect the link rather than treating it as absent."""
        policy = models.LinkPresencePolicy(
            name='grafana',
            slug='grafana-dashboard',
            link_slug='grafana-dashboard',
            weight=10,
        )
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(
                links='{"grafana-dashboard": "https://grafana.example/d/abc"}'
            ),
            [policy],
        )
        self.assertEqual(100.0, score)
        self.assertEqual('grafana-dashboard', contribs[0].link_slug)

    def test_age_policy_fresh(self) -> None:
        now = datetime.datetime.now(datetime.UTC)
        recent = (now - datetime.timedelta(days=1)).isoformat()
        policy = models.AgePolicy(
            name='last commit',
            slug='last-commit',
            attribute_name='last_commit_at',
            weight=10,
            age_score_map={'>30d': 0, '<=30d': 100},
        )
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(last_commit_at=recent),
            [policy],
        )
        self.assertEqual(100.0, score)
        self.assertEqual('age', contribs[0].category)

    def test_age_policy_missing_contributes_zero(self) -> None:
        policy = models.AgePolicy(
            name='last commit',
            slug='last-commit',
            attribute_name='last_commit_at',
            weight=10,
            age_score_map={'>30d': 0, '<=30d': 100},
        )
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(last_commit_at=None),
            [policy],
        )
        self.assertEqual(0.0, score)

    def test_mixed_categories_weighted_average(self) -> None:
        policies: list[attribute.Policy] = [
            models.AttributePolicy(
                name='lang',
                slug='lang',
                attribute_name='lang',
                weight=50,
                value_score_map={'py': 100},
            ),
            models.PresencePolicy(
                name='desc',
                slug='desc',
                attribute_name='description',
                weight=10,
            ),
            models.LinkPresencePolicy(
                name='source',
                slug='source',
                link_slug='source-code',
                weight=20,
            ),
        ]
        proj = types.SimpleNamespace(
            lang='py',
            description='',  # missing → 0
            links={'source-code': 'https://example.com'},
        )
        score, contribs = attribute.compute_base_score(proj, policies)
        # (100*50 + 0*10 + 100*20) / 80 = 87.5
        self.assertAlmostEqual(87.5, score, places=3)
        self.assertEqual(3, len(contribs))

    def test_zero_total_weight(self) -> None:
        policy = _policy(
            slug='a',
            attribute_name='lang',
            weight=0,
            value_score_map={'py': 100},
        )
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(lang='py'),
            [policy],
        )
        self.assertEqual(0.0, score)
        self.assertEqual(0.0, contribs[0].weighted_contribution)


class AnalysisResultScoreTests(unittest.TestCase):
    def _policy(self, **overrides: object) -> models.AnalysisResultPolicy:
        defaults: dict[str, object] = {
            'name': 'Error rate',
            'slug': 'error-rate',
            'result_slug': 'logzio:error-rate',
            'weight': 50,
        }
        defaults.update(overrides)
        return models.AnalysisResultPolicy(**defaults)  # type: ignore[arg-type]

    def test_pass_status_full_score(self) -> None:
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            {'logzio:error-rate': 'pass'},
        )
        self.assertEqual(100.0, score)
        self.assertEqual('logzio:error-rate', contribs[0].result_slug)
        self.assertEqual('analysis_result', contribs[0].category)

    def test_fail_status_zero(self) -> None:
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            {'logzio:error-rate': 'fail'},
        )
        self.assertEqual(0.0, score)

    def test_missing_result_contributes_zero(self) -> None:
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            {},
        )
        self.assertEqual(0.0, score)
        self.assertEqual(0.0, contribs[0].mapped_score)
        self.assertIsNone(contribs[0].value)


class DeploymentStatusScoreTests(unittest.TestCase):
    def _policy(self, **overrides: object) -> models.DeploymentStatusPolicy:
        defaults: dict[str, object] = {
            'name': 'Prod deploy health',
            'slug': 'prod-deploy-health',
            'environment_slug': 'production',
            'weight': 50,
        }
        defaults.update(overrides)
        return models.DeploymentStatusPolicy(**defaults)  # type: ignore[arg-type]

    def test_success_full_score(self) -> None:
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            deployment_statuses={'production': 'success'},
        )
        self.assertEqual(100.0, score)
        self.assertEqual('production', contribs[0].environment_slug)
        self.assertEqual('deployment_status', contribs[0].category)
        self.assertEqual('success', contribs[0].value)

    def test_failed_zero(self) -> None:
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            deployment_statuses={'production': 'failed'},
        )
        self.assertEqual(0.0, score)

    def test_no_deployment_uses_missing_key(self) -> None:
        # Project not deployed to the env yet → neutral by default, so a
        # never-deployed project is not penalized.
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            deployment_statuses={},
        )
        self.assertEqual(100.0, score)
        self.assertIsNone(contribs[0].value)
        self.assertEqual(100.0, contribs[0].mapped_score)

    def test_other_environment_ignored(self) -> None:
        # A failed deploy in a different env must not affect a policy
        # scoped to production.
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            deployment_statuses={'staging': 'failed'},
        )
        self.assertEqual(100.0, score)


class EdgeAttributeScoreTests(unittest.TestCase):
    def _policy(self, **overrides: object) -> models.EdgeAttributePolicy:
        defaults: dict[str, object] = {
            'name': 'Acceptance tests',
            'slug': 'acceptance-tests',
            'attribute_name': 'acceptance_status',
            'weight': 50,
            'value_score_map': {'passing': 100, 'failing': 0},
        }
        defaults.update(overrides)
        return models.EdgeAttributePolicy(**defaults)  # type: ignore[arg-type]

    def test_one_environment(self) -> None:
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy(environment_slug='production')],
            environment_edges={
                'production': {'acceptance_status': 'passing'},
                'staging': {'acceptance_status': 'failing'},
            },
        )
        self.assertEqual(100.0, score)
        self.assertEqual('edge_attribute', contribs[0].category)
        self.assertEqual('production', contribs[0].environment_slug)
        self.assertEqual('passing', contribs[0].value)

    def test_all_environments_take_lowest_score(self) -> None:
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            environment_edges={
                'production': {'acceptance_status': 'passing'},
                'staging': {'acceptance_status': 'failing'},
            },
        )
        self.assertEqual(0.0, score)
        self.assertEqual('failing', contribs[0].value)

    def test_unset_url_scores_missing_score(self) -> None:
        policy = self._policy(
            attribute_name='url',
            value_score_map=None,
            environment_slug='production',
            missing_score=10,
        )
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(),
            [policy],
            environment_edges={'production': {}},
        )
        self.assertEqual(10.0, score)

    def test_set_url_scores_present_score(self) -> None:
        policy = self._policy(attribute_name='url', value_score_map=None)
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(),
            [policy],
            environment_edges={'production': {'url': 'https://x'}},
        )
        self.assertEqual(100.0, score)

    def test_no_edge_to_environment_scores_missing_score(self) -> None:
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy(environment_slug='production', missing_score=40)],
            environment_edges={'staging': {'acceptance_status': 'passing'}},
        )
        self.assertEqual(40.0, score)

    def test_no_environments_scores_missing_score(self) -> None:
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy(missing_score=30)],
        )
        self.assertEqual(30.0, score)

    def test_unmapped_value_scores_zero(self) -> None:
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            environment_edges={'production': {'acceptance_status': 'odd'}},
        )
        self.assertEqual(0.0, score)

    def test_range_map(self) -> None:
        policy = self._policy(
            attribute_name='uptime',
            value_score_map=None,
            range_score_map={'0..98.9': 0, '99..100': 100},
        )
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(),
            [policy],
            environment_edges={'production': {'uptime': 99.5}},
        )
        self.assertEqual(100.0, score)


class ConditionScoreTests(unittest.TestCase):
    def _policy(self, **overrides: object) -> models.ConditionPolicy:
        defaults: dict[str, object] = {
            'name': 'No deprecated dependencies',
            'slug': 'no-deprecated-dependencies',
            'weight': 50,
            'condition': {
                'relationship': {
                    'quantifier': 'none',
                    'where': {
                        'attribute': 'deprecated',
                        'op': 'eq',
                        'value': True,
                    },
                }
            },
        }
        defaults.update(overrides)
        return models.ConditionPolicy(**defaults)  # type: ignore[arg-type]

    def test_clean_dependencies_full_score(self) -> None:
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            neighbours=[{'deprecated': False}, {}],
        )
        self.assertEqual(100.0, score)
        self.assertEqual('condition', contribs[0].category)
        self.assertTrue(contribs[0].condition_result)
        self.assertTrue(contribs[0].value)

    def test_deprecated_dependency_penalized(self) -> None:
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            neighbours=[{'deprecated': True}],
        )
        self.assertEqual(0.0, score)
        self.assertFalse(contribs[0].condition_result)

    def test_matched_neighbours_names_offending_dependency(self) -> None:
        score, contribs = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            neighbours=[
                {
                    'id': '1',
                    'name': 'Mapping',
                    'slug': 'm',
                    'deprecated': True,
                },
                {'id': '2', 'name': 'Lists', 'slug': 'l', 'deprecated': False},
            ],
        )
        self.assertEqual(0.0, score)
        matched = contribs[0].matched_neighbours
        self.assertEqual(['1'], [m.id for m in matched])
        self.assertEqual('Mapping', matched[0].name)

    def test_clean_dependencies_have_no_matched_neighbours(self) -> None:
        _, contribs = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
            neighbours=[{'id': '2', 'name': 'Lists', 'deprecated': False}],
        )
        self.assertEqual([], contribs[0].matched_neighbours)

    def test_no_neighbours_argument_defaults_empty(self) -> None:
        # A condition policy must still contribute when no neighbour list
        # is supplied; quantifier semantics give the empty set an answer.
        score, _ = attribute.compute_base_score(
            types.SimpleNamespace(),
            [self._policy()],
        )
        self.assertEqual(100.0, score)

    def test_mixed_with_other_categories(self) -> None:
        policies: list[attribute.Policy] = [
            models.AttributePolicy(
                name='lang',
                slug='lang',
                attribute_name='lang',
                weight=50,
                value_score_map={'py': 100},
            ),
            self._policy(weight=50),
        ]
        proj = types.SimpleNamespace(lang='py')
        score, contribs = attribute.compute_base_score(
            proj, policies, neighbours=[{'deprecated': True}]
        )
        # (100*50 + 0*50) / 100 = 50
        self.assertEqual(50.0, score)
        self.assertEqual(2, len(contribs))


class MaxScoreTests(unittest.TestCase):
    def _max(self, policy: attribute.Policy) -> float:
        return attribute.max_score(policy)

    def test_attribute_value_map(self) -> None:
        policy = _policy(
            slug='a',
            attribute_name='lang',
            weight=1,
            value_score_map={'py': 80, 'js': 20},
        )
        self.assertEqual(80.0, self._max(policy))

    def test_attribute_range_map(self) -> None:
        policy = _policy(
            slug='a',
            attribute_name='cov',
            weight=1,
            range_score_map={'0..49': 10, '50..100': 90},
        )
        self.assertEqual(90.0, self._max(policy))

    def test_presence_and_link_presence(self) -> None:
        presence = models.PresencePolicy(
            name='p', slug='p', attribute_name='x', weight=1, present_score=70
        )
        link = models.LinkPresencePolicy(
            name='l', slug='l', link_slug='repo', weight=1
        )
        self.assertEqual(70.0, self._max(presence))
        self.assertEqual(100.0, self._max(link))

    def test_age(self) -> None:
        policy = models.AgePolicy(
            name='a',
            slug='a',
            attribute_name='updated',
            weight=1,
            age_score_map={'<7d': 60, '>=7d': 0},
        )
        self.assertEqual(60.0, self._max(policy))

    def test_age_skips_unreachable_entries(self) -> None:
        """An entry that an earlier entry covers is never the score."""
        for age_score_map, expected in (
            ({'>0s': 20, '>=1d': 100}, 20.0),
            ({'<1d': 20, '>=1d': 100}, 100.0),
            ({'>=1d': 100, '>0s': 20}, 100.0),
        ):
            policy = models.AgePolicy(
                name='a',
                slug='a',
                attribute_name='updated',
                weight=1,
                age_score_map=age_score_map,
            )
            with self.subTest(age_score_map=age_score_map):
                self.assertEqual(expected, self._max(policy))

    def test_status_maps(self) -> None:
        analysis = models.AnalysisResultPolicy(
            name='a',
            slug='a',
            result_slug='r',
            weight=1,
            status_score_map={'pass': 75, 'fail': 0},
        )
        deploy = models.DeploymentStatusPolicy(
            name='d',
            slug='d',
            environment_slug='prod',
            weight=1,
            status_score_map={'success': 90, 'missing': 40},
        )
        self.assertEqual(75.0, self._max(analysis))
        self.assertEqual(90.0, self._max(deploy))

    def test_edge_attribute(self) -> None:
        presence = models.EdgeAttributePolicy(
            name='e', slug='e', attribute_name='x', weight=1, present_score=85
        )
        mapped = models.EdgeAttributePolicy(
            name='e',
            slug='e',
            attribute_name='x',
            weight=1,
            value_score_map={'a': 30},
            missing_score=50,
        )
        self.assertEqual(85.0, self._max(presence))
        self.assertEqual(50.0, self._max(mapped))

    def test_condition(self) -> None:
        policy = models.ConditionPolicy.model_validate(
            {
                'name': 'c',
                'slug': 'c',
                'weight': 1,
                'condition': {'attribute': 'x', 'op': 'present'},
                'true_score': 65,
                'false_score': 10,
            }
        )
        self.assertEqual(65.0, self._max(policy))

    def test_contribution_carries_max_score_and_hint(self) -> None:
        policy = _policy(
            slug='a',
            attribute_name='lang',
            weight=1,
            value_score_map={'py': 80, 'js': 20},
        )
        policy.hint = 'Use Python'
        _, contribs = attribute.compute_base_score(
            types.SimpleNamespace(lang='js'), [policy]
        )
        self.assertEqual(80.0, contribs[0].max_score)
        self.assertEqual(20.0, contribs[0].mapped_score)
        self.assertEqual('Use Python', contribs[0].hint)
