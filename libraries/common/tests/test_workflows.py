"""Tests for the workflow graph validation and step type registry."""

import sys
import typing
import unittest

import pydantic

from imbi.common.workflows import graph, registry, validation
from imbi.common.workflows.registry import slack as slack_step


def _node(
    node_id: str, step: str, params: dict[str, typing.Any] | None = None
) -> dict[str, typing.Any]:
    return {
        'id': node_id,
        'key': node_id,
        'type': step,
        'title': node_id.title(),
        'position': {'x': 0, 'y': 0},
        'params': params or {},
    }


DEPLOY = {'project_id': 'p1', 'environment': 'staging', 'version': '1.0'}
DECIDE = {'model_id': 'm1', 'prompt': 'Ship it?', 'branches': ['yes', 'no']}


def _graph(
    nodes: list[dict[str, typing.Any]], edges: list[tuple[str, int, str]]
) -> graph.Graph:
    return graph.Graph.model_validate(
        {
            'nodes': nodes,
            'edges': [
                {'source': s, 'port': p, 'target': t} for s, p, t in edges
            ],
        }
    )


def _check(
    nodes: list[dict[str, typing.Any]],
    edges: list[tuple[str, int, str]],
    settings: dict[str, typing.Any] | None = None,
) -> list[graph.ValidationIssue]:
    return validation.validate(
        _graph(nodes, edges), graph.Settings.model_validate(settings or {})
    ).issues


def _codes(issues: list[graph.ValidationIssue]) -> set[str]:
    return {i.code for i in issues}


PAUSE_EDGES = [('start', 0, 'pause')]


def _sized(size: int) -> list[dict[str, typing.Any]]:
    """A trigger and a wait whose graph is ``size`` bytes of JSON."""
    nodes = [
        _node('start', 'manual'),
        _node('pause', 'wait', {'duration': '1m'}),
    ]
    used = len(_graph(nodes, PAUSE_EDGES).model_dump_json().encode())
    nodes[1]['title'] += 'x' * (size - used)
    return nodes


class ValidationTestCase(unittest.TestCase):
    def test_valid_graph(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node('decide', 'model_decision', DECIDE),
                _node('ship', 'deploy', DEPLOY),
                _node('pause', 'wait', {'duration': '10m'}),
            ],
            [
                ('start', 0, 'decide'),
                ('decide', 0, 'ship'),
                ('decide', 1, 'pause'),
            ],
        )
        self.assertEqual(issues, [])

    def test_unknown_type(self) -> None:
        issues = _check(
            [_node('start', 'manual'), _node('x', 'carrier_pigeon')],
            [('start', 0, 'x')],
        )
        self.assertIn('unknown_type', _codes(issues))

    def test_cycle(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node('a', 'wait', {'duration': '1m'}),
                _node('b', 'wait', {'duration': '1m'}),
            ],
            [('start', 0, 'a'), ('a', 0, 'b'), ('b', 0, 'a')],
        )
        self.assertIn('cycle', _codes(issues))

    def test_dangling_reference(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node('ship', 'deploy', {**DEPLOY, 'version': '{{ nope.v }}'}),
            ],
            [('start', 0, 'ship')],
        )
        self.assertIn('unknown_reference', _codes(issues))

    def test_reference_to_downstream_node(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node('ship', 'deploy', {**DEPLOY, 'version': '{{ wait1 }}'}),
                _node('wait1', 'wait', {'duration': '1m'}),
            ],
            [('start', 0, 'ship'), ('ship', 0, 'wait1')],
        )
        self.assertIn('unknown_reference', _codes(issues))

    def test_upstream_and_trigger_references(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node('decide', 'model_decision', DECIDE),
                _node(
                    'ship',
                    'deploy',
                    {
                        **DEPLOY,
                        'version': '{{ trigger.version }}',
                        'environment': '{{ decide.choice | upper }}',
                    },
                ),
            ],
            [('start', 0, 'decide'), ('decide', 0, 'ship')],
        )
        self.assertEqual(issues, [])

    def test_edge_into_trigger(self) -> None:
        issues = _check(
            [_node('start', 'manual'), _node('other', 'manual')],
            [('start', 0, 'other')],
        )
        self.assertIn('edge_into_trigger', _codes(issues))

    def test_no_trigger_and_unreachable(self) -> None:
        issues = _check([_node('a', 'wait', {'duration': '1m'})], [])
        self.assertEqual(_codes(issues), {'no_trigger', 'unreachable'})

    def test_port_out_of_range(self) -> None:
        issues = _check(
            [_node('start', 'manual'), _node('a', 'wait', {'duration': '1m'})],
            [('start', 1, 'a')],
        )
        self.assertIn('port_out_of_range', _codes(issues))

    def test_case_mode_has_a_port_per_case_and_no_match(self) -> None:
        row = {'a': 'a', 'operator': 'equals', 'b': 'a'}
        nodes = [
            _node('start', 'manual'),
            _node(
                'check',
                'condition',
                {
                    'mode': 'case',
                    'cases': [
                        {'conditions': [row]},
                        {'conditions': [row]},
                    ],
                },
            ),
            _node('a', 'wait', {'duration': '1m'}),
        ]
        for port, expected in ((2, set()), (3, {'port_out_of_range'})):
            with self.subTest(port=port):
                issues = _check(
                    nodes, [('start', 0, 'check'), ('check', port, 'a')]
                )
                self.assertEqual(_codes(issues), expected)

    def test_duplicate_key(self) -> None:
        second = _node('b', 'wait', {'duration': '1m'})
        second['key'] = 'a'
        nodes = [
            _node('start', 'manual'),
            _node('a', 'wait', {'duration': '1m'}),
            second,
        ]
        issues = _check(nodes, [('start', 0, 'a'), ('start', 0, 'b')])
        self.assertIn('duplicate_key', _codes(issues))

    def test_missing_param_is_warning_wrong_type_is_error(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node(
                    'decide',
                    'model_decision',
                    {**DECIDE, 'min_confidence': 'high', 'prompt': None},
                ),
                _node('ship', 'deploy', {}),
            ],
            [('start', 0, 'decide'), ('decide', 0, 'ship')],
        )
        by_code = {(i.code, i.severity, i.node_id) for i in issues}
        self.assertIn(('missing_param', 'warning', 'ship'), by_code)
        self.assertIn(('invalid_param', 'error', 'decide'), by_code)

    def test_duplicate_branches(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node(
                    'decide',
                    'model_decision',
                    {**DECIDE, 'branches': ['y', 'y']},
                ),
            ],
            [('start', 0, 'decide')],
        )
        self.assertEqual(
            [(i.code, i.node_id) for i in issues],
            [('invalid_param', 'decide')],
        )

    def test_any_join_overlap(self) -> None:
        nodes = [
            _node('start', 'manual'),
            _node('a', 'wait', {'duration': '1m'}),
            _node('b', 'wait', {'duration': '1m'}),
            _node('join', 'wait', {'duration': '1m'}),
        ]
        issues = _check(
            nodes,
            [
                ('start', 0, 'a'),
                ('start', 0, 'b'),
                ('a', 0, 'join'),
                ('b', 0, 'join'),
            ],
        )
        self.assertIn('any_join_overlap', _codes(issues))

    def test_any_join_on_exclusive_branches(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node('decide', 'model_decision', DECIDE),
                _node('a', 'wait', {'duration': '1m'}),
                _node('b', 'deploy', DEPLOY),
                _node('page', 'wait', {'duration': '1m'}),
            ],
            [
                ('start', 0, 'decide'),
                ('decide', 0, 'a'),
                ('decide', 1, 'b'),
                ('a', 0, 'page'),
                ('b', 1, 'page'),
            ],
        )
        self.assertEqual(issues, [])

    def test_one_per_key(self) -> None:
        settings = {
            'concurrency_mode': 'one_per_key',
            'concurrency_key': '{{ trigger.service }}',
        }
        nodes = [
            _node('start', 'manual'),
            _node('cron', 'schedule', {'cron': '0 * * * *'}),
            _node('a', 'wait', {'duration': '1m'}),
        ]
        edges = [('start', 0, 'a'), ('cron', 0, 'a')]
        codes = _codes(_check(nodes, edges, settings))
        self.assertIn('concurrency_key_input_missing', codes)
        self.assertIn('concurrency_key_with_schedule', codes)
        nodes = [
            _node('start', 'manual', {'inputs': [{'name': 'service'}]}),
            _node('a', 'wait', {'duration': '1m'}),
        ]
        self.assertEqual(_check(nodes, [('start', 0, 'a')], settings), [])

    def test_one_per_key_on_a_nested_webhook_field(self) -> None:
        settings = {
            'concurrency_mode': 'one_per_key',
            'concurrency_key': '{{ trigger.payload.repository.name }}',
        }
        hook = _node('hook', 'webhook', {'webhook_id': 'wh-1'})
        wait = _node('a', 'wait', {'duration': '1m'})
        self.assertEqual(
            _check([hook, wait], [('hook', 0, 'a')], settings), []
        )
        # A manual input is a scalar: it has no nested field.
        start = _node('start', 'manual', {'inputs': [{'name': 'payload'}]})
        codes = _codes(
            _check(
                [hook, start, wait],
                [('hook', 0, 'a'), ('start', 0, 'a')],
                settings,
            )
        )
        self.assertIn('concurrency_key_input_missing', codes)

    def test_one_per_key_with_alternatives(self) -> None:
        settings = {
            'concurrency_mode': 'one_per_key',
            'concurrency_key': '{{ trigger.service or trigger.project }}',
        }
        wait = _node('a', 'wait', {'duration': '1m'})
        start = _node('start', 'manual', {'inputs': [{'name': 'project'}]})
        self.assertEqual(
            _check([start, wait], [('start', 0, 'a')], settings), []
        )
        start = _node('start', 'manual', {'inputs': [{'name': 'other'}]})
        issues = _check([start, wait], [('start', 0, 'a')], settings)
        self.assertEqual(
            [i.code for i in issues], ['concurrency_key_input_missing']
        )

    def test_dedupe_key(self) -> None:
        hook = _node('hook', 'webhook', {'webhook_id': 'wh-1'})
        wait = _node('a', 'wait', {'duration': '1m'})
        settings: dict[str, typing.Any] = {
            'dedupe_key': '{{ trigger.payload.repository.full_name }}:'
            '{{ trigger.payload.workflow_run.head_sha }}',
            'dedupe_window_seconds': 14 * 86400,
        }
        self.assertEqual(
            _check([hook, wait], [('hook', 0, 'a')], settings), []
        )
        # No window: the key skips a repeat forever.
        self.assertEqual(
            _check(
                [hook, wait],
                [('hook', 0, 'a')],
                {'dedupe_key': settings['dedupe_key']},
            ),
            [],
        )
        # Dedupe does not depend on the concurrency mode.
        settings['concurrency_mode'] = 'one_at_a_time'
        self.assertEqual(
            _check([hook, wait], [('hook', 0, 'a')], settings), []
        )

    def test_dedupe_key_rules(self) -> None:
        settings = {'dedupe_key': '{{ trigger.repo }}@{{ trigger.sha }}'}
        nodes = [
            _node('start', 'manual', {'inputs': [{'name': 'repo'}]}),
            _node('cron', 'schedule', {'cron': '0 * * * *'}),
            _node('a', 'wait', {'duration': '1m'}),
        ]
        edges = [('start', 0, 'a'), ('cron', 0, 'a')]
        issues = _check(nodes, edges, settings)
        self.assertEqual(
            [(i.code, i.node_id) for i in issues],
            [('dedupe_key_with_schedule', 'cron')],
        )
        nodes = [
            _node(
                'start',
                'manual',
                {'inputs': [{'name': 'repo'}, {'name': 'sha'}]},
            ),
            _node('a', 'wait', {'duration': '1m'}),
        ]
        self.assertEqual(_check(nodes, [('start', 0, 'a')], settings), [])

    def test_manual_trigger_need_not_declare_dedupe_inputs(self) -> None:
        # A webhook key names a nested field, which no manual input
        # name can match. Manual runs are never deduped.
        settings = {'dedupe_key': '{{ trigger.payload.repo.sha }}'}
        nodes = [
            _node('start', 'manual'),
            _node('hook', 'webhook', {'webhook_id': 'wh-1'}),
            _node('a', 'wait', {'duration': '1m'}),
        ]
        edges = [('start', 0, 'a'), ('hook', 0, 'a')]
        self.assertEqual(_check(nodes, edges, settings), [])
        for key in ('{{ repo }}', 'plain', '{{ trigger.repo | upper }}'):
            with self.subTest(key=key):
                self.assertEqual(
                    _codes(
                        _check(nodes, [('start', 0, 'a')], {'dedupe_key': key})
                    ),
                    {'invalid_dedupe_key'},
                )

    def test_dedupe_window_without_key(self) -> None:
        nodes = [
            _node('start', 'manual'),
            _node('a', 'wait', {'duration': '1m'}),
        ]
        self.assertEqual(
            _codes(
                _check(
                    nodes, [('start', 0, 'a')], {'dedupe_window_seconds': 60}
                )
            ),
            {'dedupe_window_without_key'},
        )

    def test_one_per_key_with_two_references(self) -> None:
        settings = {
            'concurrency_mode': 'one_per_key',
            'concurrency_key': '{{ trigger.repo }}/{{ trigger.env }}',
        }
        nodes = [
            _node('start', 'manual', {'inputs': [{'name': 'repo'}]}),
            _node('a', 'wait', {'duration': '1m'}),
        ]
        self.assertEqual(
            _codes(_check(nodes, [('start', 0, 'a')], settings)),
            {'concurrency_key_input_missing'},
        )

    def test_size_limit(self) -> None:
        nodes = [_node('start', 'manual')] + [
            _node(f'n{i}', 'wait', {'duration': '1m'})
            for i in range(validation.MAX_NODES)
        ]
        self.assertEqual(_codes(_check(nodes, [])), {'too_many_nodes'})

    def test_graph_at_byte_limit(self) -> None:
        self.assertEqual(_check(_sized(256 * 1024), PAUSE_EDGES), [])

    def test_graph_over_byte_limit(self) -> None:
        issues = _check(_sized(256 * 1024 + 1), PAUSE_EDGES)
        self.assertEqual(_codes(issues), {'graph_too_large'})

    def test_duplicate_edge(self) -> None:
        issues = _check(
            [_node('start', 'manual'), _node('a', 'wait', {'duration': '1m'})],
            [('start', 0, 'a'), ('start', 0, 'a')],
        )
        self.assertEqual(
            [(i.code, i.edge_index) for i in issues], [('duplicate_edge', 1)]
        )

    def test_wide_any_join_at_limits_call_budget(self) -> None:
        # A chain of decisions, each with its second port into one join:
        # 100 nodes, 197 edges, and branch sets of up to 98 entries.
        count = validation.MAX_NODES - 2
        nodes = [
            _node('start', 'manual'),
            _node('join', 'wait', {'duration': '1m'}),
        ]
        nodes += [
            _node(f'd{i}', 'model_decision', DECIDE) for i in range(count)
        ]
        edges = [('start', 0, 'd0')]
        edges += [(f'd{i}', 0, f'd{i + 1}') for i in range(count - 1)]
        edges += [(f'd{i}', 1, 'join') for i in range(count)]
        edges.append((f'd{count - 1}', 0, 'join'))
        # Count Python calls (generator steps included), not wall time,
        # so CI load and coverage do not change the result. The old
        # pairwise any-join check made millions of calls here; the
        # indexed one makes a small fraction of the budget.
        calls = 0

        def profile(_frame: object, event: str, _arg: object) -> None:
            nonlocal calls
            if event == 'call':
                calls += 1

        sys.setprofile(profile)
        try:
            issues = _check(nodes, edges)
        finally:
            sys.setprofile(None)
        self.assertLess(calls, 1_000_000)
        self.assertEqual(issues, [])


LOOP = {'items': '{{ trigger.items }}'}
SLACK = {'channel': 'C0123456789', 'text': '{{ index }}: {{ item.name }}'}


class ForEachValidationTestCase(unittest.TestCase):
    def _loop(
        self,
        extra_nodes: list[dict[str, typing.Any]] | None = None,
        extra_edges: list[tuple[str, int, str]] | None = None,
        tell: dict[str, typing.Any] | None = None,
    ) -> list[graph.ValidationIssue]:
        return _check(
            [
                _node('start', 'manual'),
                _node('each', 'for_each', LOOP),
                _node('tell', 'slack', tell or SLACK),
                _node('after', 'wait', {'duration': '1m'}),
                *(extra_nodes or []),
            ],
            [
                ('start', 0, 'each'),
                ('each', 0, 'tell'),
                ('each', 1, 'after'),
                *(extra_edges or []),
            ],
        )

    def test_body_can_use_item_and_index(self) -> None:
        self.assertEqual(self._loop(), [])

    def test_item_outside_a_body_is_unknown(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node('tell', 'slack', SLACK),
            ],
            [('start', 0, 'tell')],
        )
        self.assertEqual(_codes(issues), {'unknown_reference'})

    def test_after_the_loop_cannot_reference_the_body(self) -> None:
        issues = self._loop(
            [_node('late', 'slack', {**SLACK, 'text': '{{ tell.ts }}'})],
            [('each', 1, 'late')],
        )
        self.assertEqual(_codes(issues), {'unknown_reference'})

    def test_after_the_loop_can_reference_its_results(self) -> None:
        issues = self._loop(
            [_node('late', 'slack', {**SLACK, 'text': '{{ each.results }}'})],
            [('each', 1, 'late')],
        )
        self.assertEqual(issues, [])

    def test_body_is_entered_only_through_each(self) -> None:
        issues = self._loop(extra_edges=[('each', 1, 'tell')])
        self.assertEqual(_codes(issues), {'for_each_body_entry'})
        issues = self._loop(extra_edges=[('after', 0, 'tell')])
        self.assertEqual(_codes(issues), {'for_each_body_entry'})

    def test_nested_for_each_is_refused(self) -> None:
        issues = self._loop(
            [_node('inner', 'for_each', LOOP)], [('tell', 0, 'inner')]
        )
        self.assertIn('nested_for_each', _codes(issues))

    def test_item_and_index_keys_are_reserved(self) -> None:
        issues = self._loop([_node('item', 'wait', {'duration': '1m'})])
        self.assertIn('reserved_key', _codes(issues))
        self.assertNotIn(
            'reserved_key',
            _codes(_check([_node('index', 'manual')], [])),
        )

    def test_id_of_an_item_step_is_taken(self) -> None:
        issues = self._loop(
            [{**_node('tell.0', 'wait', {'duration': '1m'}), 'key': 'x'}],
            [('start', 0, 'tell.0')],
        )
        self.assertEqual(_codes(issues), {'item_id_conflict'})

    def test_items_must_be_one_reference(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node('each', 'for_each', {'items': 'a, b'}),
            ],
            [('start', 0, 'each')],
        )
        self.assertEqual(_codes(issues), {'invalid_param'})
        issues = _check(
            [
                _node('start', 'manual'),
                _node('each', 'for_each', {**LOOP, 'concurrency': 2}),
            ],
            [('start', 0, 'each')],
        )
        self.assertEqual(_codes(issues), {'invalid_param'})


class StepFieldValidationTestCase(unittest.TestCase):
    """A reference names a top-level field of the step's output."""

    def _ticket(self, text: str) -> list[graph.ValidationIssue]:
        return _check(
            [
                _node('start', 'manual'),
                _node('ticket', 'get_ticket', {'ticket': 'T-1'}),
                _node(
                    'tell', 'slack', {'channel': 'C0123456789', 'text': text}
                ),
            ],
            [('start', 0, 'ticket'), ('ticket', 0, 'tell')],
        )

    def test_flat_output_under_result(self) -> None:
        issues = self._ticket('{{ ticket.result.labels }}')
        self.assertEqual(_codes(issues), {'unknown_output_field'})
        self.assertEqual(issues[0].node_id, 'tell')
        self.assertIn('{{ ticket.result }}', issues[0].message)
        self.assertIn('get_ticket', issues[0].message)
        self.assertIn('labels', issues[0].message)

    def test_unknown_field_reported_once(self) -> None:
        issues = self._ticket('{{ ticket.nope }} {{ ticket["nope"] }}')
        self.assertEqual([i.code for i in issues], ['unknown_output_field'])

    def test_known_fields(self) -> None:
        for text in (
            '{{ ticket.labels }}',
            "{{ ticket['status'] }}",
            "{{ ticket.labels | join(', ') }}",
            '{{ ticket.pull_requests[0].url }}',
            '{{ ticket.custom_fields.anything }}',
            '{{ ticket.items() }}',
            "{{ ticket.get('nope') }}",
            '{% for ticket in [1] %}{{ ticket.nope }}{% endfor %}',
            '{{ ticket.labels }}'
            '{% for ticket in [{"result": 1}] %}{{ ticket.result }}'
            '{% endfor %}',
            '{% with ticket = {} %}{{ ticket.nope }}{% endwith %}',
            '{% macro m(ticket) %}{{ ticket.nope }}{% endmacro %}',
            '{% set ticket = {} %}{{ ticket.nope }}',
            '{% macro m(ticket, value=ticket.nope) %}{{ value }}'
            '{% endmacro %}',
            '{% macro ticket() %}ok{% endmacro %}{{ ticket.name }}',
            '{{ trigger.anything }}',
            '{{ start.anything }}',
        ):
            with self.subTest(text):
                self.assertEqual(self._ticket(text), [])

    def test_name_outside_its_loop_is_checked(self) -> None:
        issues = self._ticket(
            '{% for ticket in [1] %}{{ ticket.result }}{% endfor %}'
            '{{ ticket.nope }}'
        )
        self.assertEqual([i.code for i in issues], ['unknown_output_field'])
        self.assertIn('{{ ticket.nope }}', issues[0].message)

    def test_macro_default_of_a_step_is_checked(self) -> None:
        issues = self._ticket(
            '{% macro m(value=ticket.nope) %}{{ value }}{% endmacro %}'
        )
        self.assertEqual([i.code for i in issues], ['unknown_output_field'])

    def test_later_step_is_only_an_unknown_reference(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node('ship', 'deploy', {**DEPLOY, 'version': '{{ a.nope }}'}),
                _node('a', 'wait', {'duration': '1m'}),
            ],
            [('start', 0, 'ship'), ('ship', 0, 'a')],
        )
        self.assertEqual(_codes(issues), {'unknown_reference'})

    def test_body_item_is_not_checked(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node('ticket', 'get_ticket', {'ticket': 'T-1'}),
                _node('each', 'for_each', {'items': '{{ ticket.labels }}'}),
                _node('tell', 'slack', SLACK),
            ],
            [
                ('start', 0, 'ticket'),
                ('ticket', 0, 'each'),
                ('each', 0, 'tell'),
            ],
        )
        self.assertEqual(issues, [])


class RegistryTestCase(unittest.TestCase):
    def test_webhook_delivery_id_selector_is_a_json_pointer(self) -> None:
        params = registry.STEP_TYPES['webhook'].params
        for value in (None, '', '/payload/id'):
            params.model_validate(
                {'webhook_id': 'wh-1', 'delivery_id_selector': value}
            )
        with self.assertRaises(pydantic.ValidationError):
            params.model_validate(
                {'webhook_id': 'wh-1', 'delivery_id_selector': 'payload/id'}
            )

    def test_slack_message_params(self) -> None:
        params = registry.STEP_TYPES['slack_message'].params
        found = params.model_validate(
            {
                'channels': [' #deploys ', 'C0123456789', ''],
                'users': ['a@example.com', 'U0123456789', 'B0123456789'],
                'pattern': '(?i)deploy',
            }
        ).model_dump()
        self.assertEqual(found['channels'], ['deploys', 'C0123456789'])
        for bad in (
            {},
            {'channels': [' '], 'pattern': ''},
            {'channels': ['#']},
            # These alone match almost every message.
            {'sender': 'bot'},
            {'not_contains_text': ['a']},
            {'thread': 'standalone'},
            {'pattern': 'a', 'sender': 'nobody'},
            {'pattern': '('},
            # RE2 has no backreferences.
            {'pattern': r'(a)\1'},
        ):
            with (
                self.subTest(bad=bad),
                self.assertRaises(pydantic.ValidationError),
            ):
                params.model_validate(bad)

    def test_slack_reaction_params(self) -> None:
        params = registry.STEP_TYPES['slack_reaction'].params
        found = params.model_validate(
            {
                'reactions': [' :Ticket: ', '+1::skin-tone-2', ''],
                'channels': ['#security'],
            }
        ).model_dump()
        self.assertEqual(found['reactions'], ['ticket', '+1'])
        self.assertEqual(found['channels'], ['security'])
        for bad in (
            {},
            {'channels': ['security']},
            {'reactions': []},
            {'reactions': [' ', '::']},
            {'reactions': ['ticket'], 'thread': 'nowhere'},
        ):
            with (
                self.subTest(bad=bad),
                self.assertRaises(pydantic.ValidationError),
            ):
                params.model_validate(bad)

    def test_describe(self) -> None:
        described = {
            name: step.describe() for name, step in registry.STEP_TYPES.items()
        }
        self.assertEqual(
            set(described),
            {
                'manual',
                'schedule',
                'webhook',
                'ticket_state_changed',
                'ticket_commented',
                'ticket_fields_changed',
                'ticket_labels_changed',
                'deployment_recorded',
                'release_recorded',
                'slack_message',
                'slack_reaction',
                'wait',
                'model_decision',
                'script',
                'email',
                'slack',
                'assign_ticket',
                'get_ticket',
                'update_ticket',
                'create_ticket',
                'report_check',
                'memory_read',
                'memory_edit',
                'deploy',
                'release',
                'rollback',
                'search_logs',
                'http',
                'agent',
                'llm_call',
                'condition',
                'for_each',
                'run_workflow',
                'run_swarm',
            },
        )
        self.assertIsNone(described['model_decision']['ports'])
        self.assertEqual(described['condition']['ports'], ['True', 'False'])
        self.assertEqual(described['deploy']['ports'], ['Succeeded', 'Failed'])
        self.assertEqual(described['wait']['ports'], [''])
        self.assertEqual(
            described['for_each']['ports'], ['Each', 'Done', 'Failed']
        )
        self.assertIn('properties', described['email']['params_schema'])

    def test_required_permissions(self) -> None:
        for name in ('deploy', 'rollback'):
            self.assertEqual(
                registry.STEP_TYPES[name].required_permissions({}),
                {'project:deployment:write'},
            )
        self.assertEqual(
            registry.STEP_TYPES['search_logs'].required_permissions({}),
            {'project:logs:read'},
        )
        self.assertEqual(
            registry.STEP_TYPES['wait'].required_permissions({}), set()
        )

    def test_run_workflow_wait_takes_only_a_boolean(self) -> None:
        """imbi-api's reconcile reads only JSON ``false`` as no wait."""
        model = registry.STEP_TYPES['run_workflow'].params
        for wait in ('false', 0):
            with (
                self.subTest(wait=wait),
                self.assertRaises(pydantic.ValidationError),
            ):
                model.model_validate({'workflow': 'fix', 'wait': wait})

    def test_run_workflow_params_name_their_target(self) -> None:
        properties = registry.STEP_TYPES[
            'run_workflow'
        ].params.model_json_schema()['properties']
        self.assertEqual(
            properties['trigger']['x-imbi-manual-trigger'], 'workflow'
        )
        self.assertEqual(
            properties['inputs']['x-imbi-manual-inputs'], 'workflow'
        )

    def test_report_check_params(self) -> None:
        step = registry.STEP_TYPES['report_check']
        self.assertEqual(step.required_permissions({}), {'ticket:check'})
        for params in (
            {'ticket': 'T-1', 'name': 'error-rate', 'verdict': 'fail'},
            {
                'ticket': 'T-1',
                'name': 'error-rate',
                'verdict': 'pending',
                'timeout_minutes': 90,
            },
            {
                'ticket': '{{ trigger.task_id }}',
                'name': 'error-rate',
                'verdict': '{{ watch.result.verdict }}',
                'value': '{{ watch.result.rate }}',
                'sha': '{{ trigger.commit }}',
                'environment': 'production',
            },
        ):
            with self.subTest(params=params):
                step.params.model_validate(params)
        for params in (
            {'ticket': 'T-1', 'name': 'x', 'verdict': 'bad'},
            {'ticket': 'T-1', 'name': 'x', 'verdict': 'fail', 'sha': 'zz'},
            {
                'ticket': 'T-1',
                'name': 'x',
                'verdict': 'pending',
                'timeout_minutes': 0,
            },
            {'ticket': 'T-1', 'name': '', 'verdict': 'fail'},
        ):
            with (
                self.subTest(params=params),
                self.assertRaises(pydantic.ValidationError),
            ):
                step.params.model_validate(params)

    def test_ticket_step_permissions(self) -> None:
        self.assertEqual(
            registry.STEP_TYPES['get_ticket'].required_permissions({}),
            {'ticket:read'},
        )
        update = registry.STEP_TYPES['update_ticket'].required_permissions
        self.assertEqual(update({'ticket': 'T-1'}), {'ticket:manage'})
        self.assertEqual(
            update({'hand_off': {'roles': ['tester']}}), {'ticket:manage'}
        )
        self.assertEqual(
            update({'hand_off': {'agent_id': 'a1'}}),
            {'ticket:manage', 'ticket:create'},
        )
        self.assertEqual(
            registry.STEP_TYPES['update_ticket'].ports_for({}),
            ['Updated', 'Nobody', 'Not found', 'Stage refused'],
        )

    def test_update_ticket_stage_not_in_custom_fields(self) -> None:
        params = registry.STEP_TYPES['update_ticket'].params
        params.model_validate(
            {'ticket': 'T-1', 'custom_fields': {'design': 'x'}}
        )
        with self.assertRaises(pydantic.ValidationError):
            params.model_validate(
                {'ticket': 'T-1', 'custom_fields': {'stage': 'done'}}
            )

    def test_update_ticket_joins_an_initiative_alone(self) -> None:
        params = registry.STEP_TYPES['update_ticket'].params
        step = {'ticket': 'T-1', 'initiative': 'SDLC'}
        params.model_validate({**step, 'labels_add': ['a']})
        for more in ({'stage': 'review'}, {'hand_off': {}}):
            with (
                self.subTest(more),
                self.assertRaises(pydantic.ValidationError),
            ):
                params.model_validate({**step, **more})

    def test_update_ticket_status(self) -> None:
        params = registry.STEP_TYPES['update_ticket'].params
        self.assertIsNone(params.model_validate({'ticket': 'T-1'}).status)
        for status in ('open', 'in_progress', 'needs_review'):
            step = params.model_validate({'ticket': 'T-1', 'status': status})
            self.assertEqual(step.status, status)
        for status in ('blocked', 'closed', 'held', 'queued', ''):
            with (
                self.subTest(status),
                self.assertRaises(pydantic.ValidationError),
            ):
                params.model_validate({'ticket': 'T-1', 'status': status})

    def test_update_ticket_null_role(self) -> None:
        params = registry.STEP_TYPES['update_ticket'].params
        step = params.model_validate(
            {'ticket': 'T-1', 'roles': {'tester': None, 'qa': 'a@b.example'}}
        )
        self.assertEqual(
            step.model_dump()['roles'], {'tester': None, 'qa': 'a@b.example'}
        )

    def test_create_ticket_step(self) -> None:
        step = registry.STEP_TYPES['create_ticket']
        self.assertEqual(
            step.required_permissions({'agent_id': 'a1'}), {'ticket:create'}
        )
        self.assertEqual(step.ports_for({}), ['Created', 'Failed'])
        params = step.params.model_validate(
            {
                'title': 'Nightly audit',
                'description': '{{ trigger.body }}',
                'owner': '{{ trigger.owner }}',
                'due_date': '2026-12-31',
            }
        )
        self.assertEqual(params.model_dump()['type'], 'task')
        for bad in (
            {'assignee': 'p@example.com', 'agent_id': 'a1'},
            {'owner': 'not-an-email'},
            {'due_date': 'tomorrow'},
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(pydantic.ValidationError):
                    step.params.model_validate(
                        {'title': 't', 'description': 'd', **bad}
                    )

    def test_search_logs_empty_values_take_the_default(self) -> None:
        params = registry.STEP_TYPES['search_logs'].params.model_validate(
            {'project_id': 'p1', 'limit': '', 'environments': ''}
        )
        self.assertEqual(params.model_dump()['limit'], 100)
        self.assertEqual(params.model_dump()['environments'], [])
        with self.assertRaises(pydantic.ValidationError):
            registry.STEP_TYPES['search_logs'].params.model_validate(
                {'project_id': ''}
            )

    def test_search_logs_cursor_needs_the_window(self) -> None:
        model = registry.STEP_TYPES['search_logs'].params
        with self.assertRaises(pydantic.ValidationError):
            model.model_validate({'project_id': 'p1', 'cursor': 'c1'})
        model.model_validate(
            {
                'project_id': 'p1',
                'cursor': 'c1',
                'start_time': '2026-01-01T00:00:00Z',
                'end_time': '2026-01-01T00:30:00Z',
            }
        )
        self.assertEqual(
            registry.STEP_TYPES['agent'].required_permissions({}),
            {'ticket:create'},
        )
        self.assertEqual(
            registry.STEP_TYPES['agent'].required_permissions(
                {'parent_ticket': '{{ trigger.task_id }}'}
            ),
            {'ticket:create', 'ticket:read'},
        )
        slack = registry.STEP_TYPES['slack'].required_permissions
        self.assertEqual(slack({'channel': 'C0123456789'}), set())
        self.assertEqual(slack({'ticket': 'T-12'}), {'ticket:read'})

    def test_agent_budget_follows_the_task_budget(self) -> None:
        # The limits of AgentTaskCreate.budget: 14 digits, 6 places.
        for budget, codes in (
            (0.5, set()),
            ('12345678.123456', set()),
            (0.0000001, {'invalid_param'}),
            ('123456789.5', {'invalid_param'}),
            (-1, {'invalid_param'}),
        ):
            issues = _check(
                [
                    _node('start', 'manual'),
                    _node(
                        'ask',
                        'agent',
                        {
                            'agent_id': 'a1',
                            'instruction': 'Go.',
                            'budget': budget,
                        },
                    ),
                ],
                [('start', 0, 'ask')],
            )
            self.assertEqual(_codes(issues), codes, budget)

    def test_agent_parent_ticket(self) -> None:
        for parent, codes in (
            ('T-12', set()),
            ('{{ trigger.task_id }}', set()),
            ('', set()),
            ('12', {'invalid_param'}),
            ('t-12', {'invalid_param'}),
            ('T-{{ trigger.number }}', {'invalid_param'}),
            ("{{ trigger.task_id | default('T-1') }}", {'invalid_param'}),
        ):
            issues = _check(
                [
                    _node('start', 'manual'),
                    _node(
                        'ask',
                        'agent',
                        {
                            'agent_id': 'a1',
                            'instruction': 'Go.',
                            'parent_ticket': parent,
                        },
                    ),
                ],
                [('start', 0, 'ask')],
            )
            self.assertEqual(_codes(issues), codes, parent)

    def test_slack_mention(self) -> None:
        for text, emails in (
            ('<@ada@example.com>', ['ada@example.com']),
            ('<@a@b.co><@c@d.co>', ['a@b.co', 'c@d.co']),
            ('<@a&amp;b@example.com>', ['a&amp;b@example.com']),
            ('<@ada@example>', []),
            ('<@ada@example.com|Ada>', []),
            ('<@ada @example.com>', []),
            ('<@U0123456789>', []),
            ('ada@example.com', []),
            ('<@a@' + '.' * slack_step.MAX_TEXT + ' ', []),
        ):
            with self.subTest(text=text):
                self.assertEqual(slack_step.MENTION.findall(text), emails)

    def test_slack_params(self) -> None:
        for params, codes in (
            ({'channel': 'C0123456789', 'text': 'Shipped'}, set()),
            ({'channel': 'G0123456789', 'text': '*Shipped*'}, set()),
            ({'channel': '{{ trigger.channel }}', 'text': 'x'}, set()),
            ({'channel': '#general', 'text': 'Shipped'}, {'invalid_param'}),
            ({'channel': 'C012', 'text': 'Shipped'}, {'invalid_param'}),
            ({'channel': 'D0123456789', 'text': 'x'}, {'invalid_param'}),
            (
                {'channel': 'C{{ trigger.channel }}', 'text': 'x'},
                {'invalid_param'},
            ),
            ({'channel': 'C0123456789', 'text': ''}, {'invalid_param'}),
            (
                {'channel': 'C0123456789', 'text': 'x' * 40001},
                {'invalid_param'},
            ),
            ({'channel': 'C0123456789'}, {'missing_param'}),
            ({'channel': 'C0123456789', 'text': 'x', 'ticket': 'T-12'}, set()),
            (
                {
                    'channel': 'C0123456789',
                    'text': 'x',
                    'ticket': '{{ trigger.task_id }}',
                },
                set(),
            ),
            (
                {'channel': 'C0123456789', 'text': 'x', 'ticket': '12'},
                {'invalid_param'},
            ),
            (
                {
                    'channel': 'C0123456789',
                    'text': 'x',
                    'thread_ts': '1700000000.000100',
                },
                set(),
            ),
            (
                {
                    'channel': 'C0123456789',
                    'text': 'x',
                    'thread_ts': '{{ trigger.thread_ts }}',
                },
                set(),
            ),
            (
                {
                    'channel': 'C0123456789',
                    'text': 'x',
                    'thread_ts': 'p1700000000000100',
                },
                {'invalid_param'},
            ),
            ({'user': 'ada@example.com', 'text': 'x'}, set()),
            ({'user': '{{ trigger.assignee }}', 'text': 'x'}, set()),
            (
                {'user': 'ada@example.com', 'text': 'x', 'ticket': 'T-12'},
                set(),
            ),
            ({'user': 'ada', 'text': 'x'}, {'invalid_param'}),
            ({'user': 'a{{ trigger.x }}@b.c', 'text': 'x'}, {'invalid_param'}),
            # Exactly one of channel and user.
            ({'text': 'x'}, {'invalid_param'}),
            (
                {'channel': 'C0123456789', 'user': 'a@b.c', 'text': 'x'},
                {'invalid_param'},
            ),
            # A message to a user goes in the thread of its ticket.
            (
                {
                    'user': 'ada@example.com',
                    'text': 'x',
                    'thread_ts': '1700000000.000100',
                },
                {'invalid_param'},
            ),
        ):
            issues = _check(
                [_node('start', 'manual'), _node('tell', 'slack', params)],
                [('start', 0, 'tell')],
            )
            self.assertEqual(_codes(issues), codes, params)

    def test_slack_ports(self) -> None:
        # Port 0 keeps the edges of the steps saved with one port.
        self.assertEqual(
            registry.STEP_TYPES['slack'].ports,
            ('Posted', 'No Slack user', 'No channel'),
        )

    def test_slack_team_of(self) -> None:
        params = registry.STEP_TYPES['slack'].params
        params.model_validate(
            {
                'team_of': '{{ trigger.project }}',
                'fallback_channel': 'C0123456789',
                'text': 'Hi',
            }
        )
        for bad in (
            {'team_of': 'p', 'channel': 'C0123456789'},
            {'channel': 'C0123456789', 'fallback_channel': 'C0123456789'},
            {'team_of': 'p', 'thread_ts': '1700000000.000100'},
        ):
            with self.assertRaises(pydantic.ValidationError):
                params.model_validate({'text': 'Hi', **bad})

    def test_slack_text_is_a_template(self) -> None:
        issues = _check(
            [
                _node('start', 'manual'),
                _node('ship', 'deploy', DEPLOY),
                _node(
                    'tell',
                    'slack',
                    {
                        'channel': 'C0123456789',
                        'text': 'Shipped {{ ship.deployment_id }}',
                    },
                ),
            ],
            [('start', 0, 'ship'), ('ship', 0, 'tell')],
        )
        self.assertEqual(issues, [])

    def test_slack_text_may_use_the_markdown_filter(self) -> None:
        text = 'Shipped {{ ship.deployment_id | markdown }}'
        issues = _check(
            [
                _node('start', 'manual'),
                _node('ship', 'deploy', DEPLOY),
                _node(
                    'tell', 'slack', {'channel': 'C0123456789', 'text': text}
                ),
            ],
            [('start', 0, 'ship'), ('ship', 0, 'tell')],
        )
        self.assertEqual(issues, [])

    def test_sample_outputs_match_output_schema(self) -> None:
        for step in registry.STEP_TYPES.values():
            step.output.model_validate(step.sample_output)
