"""Tests for the condition step type."""

import typing
import unittest

import pydantic

from imbi.common.workflows import graph, validation
from imbi.common.workflows.registry import condition

HOLDS = {'a': 'a', 'operator': 'equals', 'b': 'a'}
FAILS = {'a': 'a', 'operator': 'equals', 'b': 'b'}
BROKEN = {'a': 'x', 'operator': 'greater_than', 'b': 1}


def _evaluate(
    rows: list[tuple[typing.Any, str, typing.Any]],
    match: str = 'all',
    ignore_case: bool = False,
) -> condition.Output:
    return condition.evaluate(
        condition.Params.model_validate(
            {
                'conditions': [
                    {'a': a, 'operator': operator, 'b': b}
                    for a, operator, b in rows
                ],
                'match': match,
                'ignore_case': ignore_case,
            }
        )
    )


def _holds(a: typing.Any, operator: str, b: typing.Any = None) -> bool:
    return _evaluate([(a, operator, b)]).result


def _error(a: typing.Any, operator: str, b: typing.Any = None) -> str | None:
    try:
        _evaluate([(a, operator, b)])
    except condition.EvaluationError as error:
        return error.code
    return None


class ParamsTestCase(unittest.TestCase):
    def test_b_is_needed_except_for_empty_checks(self) -> None:
        for operator in ('is_empty', 'is_not_empty'):
            condition.Params.model_validate(
                {'conditions': [{'a': 'x', 'operator': operator}]}
            )
        with self.assertRaises(pydantic.ValidationError):
            condition.Params.model_validate(
                {'conditions': [{'a': 'x', 'operator': 'equals'}]}
            )

    def test_b_can_render_to_none(self) -> None:
        condition.Params.model_validate(
            {'conditions': [{'a': 'x', 'operator': 'equals', 'b': None}]}
        )

    def test_row_limits(self) -> None:
        row = {'a': 'x', 'operator': 'equals', 'b': 'x'}
        for rows in ([], [row] * 11):
            with self.assertRaises(pydantic.ValidationError):
                condition.Params.model_validate({'conditions': rows})

    def test_rendered_values_keep_their_type(self) -> None:
        for value in ('5', 5, 5.5, True, ['a'], {'k': 'v'}, None):
            params = condition.Params.model_validate(
                {'conditions': [{'a': value, 'operator': 'is_empty'}]}
            )
            self.assertEqual(params.conditions[0].a, value)
            self.assertIs(type(params.conditions[0].a), type(value))


class EvaluateTestCase(unittest.TestCase):
    def test_equals(self) -> None:
        for a, b, expected in (
            ('5', 5.0, True),
            (5, '5.00', True),
            ('0.1', 0.1, True),
            ('abc', 'abc', True),
            ('abc', 'ABC', False),
            (True, 'TRUE', True),
            ('false', False, True),
            (True, 1, False),
            (True, 'yes', False),
            (None, '', True),
            ('nan', 'nan', True),
        ):
            with self.subTest(a=a, b=b):
                self.assertIs(_holds(a, 'equals', b), expected)
                self.assertIs(_holds(a, 'not_equals', b), not expected)

    def test_ignore_case(self) -> None:
        for operator, a, b in (
            ('equals', 'Prod', 'PROD'),
            ('contains', 'Production', 'DUCT'),
            ('contains', ['Prod'], 'prod'),
            ('starts_with', 'Production', 'prod'),
            ('ends_with', 'Production', 'TION'),
            ('matches', 'Production', '^prod'),
        ):
            with self.subTest(operator):
                self.assertFalse(_holds(a, operator, b))
                self.assertTrue(
                    _evaluate([(a, operator, b)], ignore_case=True).result
                )

    def test_numbers(self) -> None:
        for a, operator, b, expected in (
            (10, 'greater_than', '9', True),
            ('10', 'greater_than', '9', True),
            ('1e3', 'greater_or_equal', 1000, True),
            (2.5, 'less_than', 3, True),
            (3, 'less_or_equal', '3.0', True),
            (3, 'less_than', 3, False),
        ):
            with self.subTest(a=a, operator=operator, b=b):
                self.assertIs(_holds(a, operator, b), expected)

    def test_not_a_number(self) -> None:
        for a, b in (
            ('ten', 9),
            (True, 0),
            ('nan', 1),
            ('inf', 1),
            (None, 1),
            ([1], 1),
        ):
            with self.subTest(a=a, b=b):
                self.assertEqual(_error(a, 'greater_than', b), 'not_a_number')

    def test_contains(self) -> None:
        self.assertTrue(_holds('production', 'contains', 'duct'))
        self.assertTrue(_holds(['a', 5], 'contains', '5'))
        self.assertTrue(_holds([True], 'contains', 'true'))
        self.assertFalse(_holds(['a'], 'contains', 'b'))
        self.assertTrue(_holds(['a'], 'not_contains', 'b'))
        self.assertTrue(_holds('5 apples', 'contains', 5))
        for a in (5, None, {'a': 1}):
            with self.subTest(a=a):
                self.assertEqual(_error(a, 'contains', 'x'), 'not_text')

    def test_text_operators(self) -> None:
        self.assertTrue(_holds('release-1.2', 'starts_with', 'release-'))
        self.assertTrue(_holds('release-1.2', 'ends_with', 1.2))
        self.assertTrue(_holds('release-1.2', 'matches', r'^release-\d'))
        self.assertFalse(_holds('hotfix', 'matches', r'^release'))
        for operator in ('starts_with', 'ends_with', 'matches'):
            with self.subTest(operator):
                self.assertEqual(_error(12, operator, '1'), 'not_text')

    def test_invalid_pattern(self) -> None:
        self.assertEqual(_error('x', 'matches', '('), 'invalid_pattern')
        self.assertEqual(_error('x', 'matches', r'(a)\1'), 'invalid_pattern')

    def test_is_empty(self) -> None:
        for value, expected in (
            (None, True),
            ('', True),
            ([], True),
            ({}, True),
            (' ', False),
            (0, False),
            (False, False),
            (['a'], False),
        ):
            with self.subTest(value=value):
                self.assertIs(_holds(value, 'is_empty'), expected)
                self.assertIs(_holds(value, 'is_not_empty'), not expected)

    def test_match(self) -> None:
        rows = [('a', 'equals', 'a'), ('a', 'equals', 'b')]
        self.assertFalse(_evaluate(rows).result)
        self.assertTrue(_evaluate(rows, match='any').result)

    def test_every_row_is_evaluated(self) -> None:
        with self.assertRaises(condition.EvaluationError):
            _evaluate(
                [('a', 'equals', 'a'), ('x', 'greater_than', 1)],
                match='any',
            )

    def test_boolean_port(self) -> None:
        for row, expected in ((HOLDS, 0), (FAILS, 1)):
            with self.subTest(row=row):
                params = condition.Params.model_validate({'conditions': [row]})
                output = condition.evaluate(params)
                self.assertEqual(condition.port(params, output), expected)

    def test_output(self) -> None:
        output = _evaluate([(5, 'greater_than', '3'), ('', 'is_empty', None)])
        self.assertEqual(
            output.model_dump(),
            {
                'result': True,
                'case': None,
                'cases': [],
                'conditions': [
                    {
                        'a': 5,
                        'operator': 'greater_than',
                        'b': '3',
                        'result': True,
                    },
                    {
                        'a': '',
                        'operator': 'is_empty',
                        'b': None,
                        'result': True,
                    },
                ],
            },
        )


def _case(
    *rows: dict[str, typing.Any], **fields: str
) -> dict[str, typing.Any]:
    return {**fields, 'conditions': list(rows)}


def _case_params(*cases: dict[str, typing.Any]) -> condition.Params:
    return condition.Params.model_validate(
        {'mode': 'case', 'cases': list(cases)}
    )


def _invalid(params: dict[str, typing.Any]) -> str:
    try:
        condition.Params.model_validate(params)
    except pydantic.ValidationError as error:
        return str(error)
    raise AssertionError(f'{params} is valid')


class CaseParamsTestCase(unittest.TestCase):
    def test_params_without_mode_are_boolean(self) -> None:
        params = condition.Params.model_validate({'conditions': [HOLDS]})
        self.assertEqual(params.mode, 'boolean')

    def test_boolean_mode_rejects_cases(self) -> None:
        self.assertIn(
            'cases are for case mode',
            _invalid({'conditions': [HOLDS], 'cases': [_case(HOLDS)]}),
        )

    def test_case_mode_rejects_conditions(self) -> None:
        self.assertIn(
            'conditions are for boolean mode',
            _invalid(
                {
                    'mode': 'case',
                    'conditions': [HOLDS],
                    'cases': [_case(HOLDS)],
                }
            ),
        )

    def test_case_limits(self) -> None:
        cases = [_case(HOLDS, label=f'case {number}') for number in range(21)]
        self.assertEqual(len(_case_params(*cases[:20]).cases), 20)
        for invalid in ([], cases):
            with self.subTest(count=len(invalid)):
                _invalid({'mode': 'case', 'cases': invalid})

    def test_case_row_limits(self) -> None:
        params = _case_params(_case(*[HOLDS] * 10))
        self.assertEqual(len(params.cases[0].conditions), 10)
        for rows in ([], [HOLDS] * 11):
            with self.subTest(count=len(rows)):
                _invalid({'mode': 'case', 'cases': [_case(*rows)]})

    def test_labels_must_differ(self) -> None:
        for second in ('red', ' red'):
            with self.subTest(second=second):
                self.assertIn(
                    'cases need different labels: red',
                    _invalid(
                        {
                            'mode': 'case',
                            'cases': [
                                _case(HOLDS, label='red'),
                                _case(HOLDS, label=second),
                            ],
                        }
                    ),
                )

    def test_label_cannot_take_the_default_of_another_case(self) -> None:
        self.assertIn(
            'cases need different labels: Case 2',
            _invalid(
                {
                    'mode': 'case',
                    'cases': [_case(HOLDS, label='Case 2'), _case(HOLDS)],
                }
            ),
        )

    def test_no_match_is_reserved(self) -> None:
        for label in ('No match', ' No match '):
            with self.subTest(label=label):
                self.assertIn(
                    'No match is the port when no case holds',
                    _invalid(
                        {'mode': 'case', 'cases': [_case(HOLDS, label=label)]}
                    ),
                )

    def test_label_cannot_be_a_template(self) -> None:
        for label in ('{{ trigger.name }}', '{% if x %}red{% endif %}'):
            with self.subTest(label=label):
                self.assertIn(
                    'a label cannot use template syntax',
                    _invalid(
                        {'mode': 'case', 'cases': [_case(HOLDS, label=label)]}
                    ),
                )

    def test_label_length(self) -> None:
        _case_params(_case(HOLDS, label='x' * 40))
        _invalid({'mode': 'case', 'cases': [_case(HOLDS, label='x' * 41)]})


class PortNamesTestCase(unittest.TestCase):
    def test_boolean_mode(self) -> None:
        for params in ({}, {'mode': 'boolean', 'conditions': [HOLDS]}):
            with self.subTest(params=params):
                self.assertEqual(
                    condition.port_names(params), ['True', 'False']
                )

    def test_case_mode(self) -> None:
        cases = [
            _case(HOLDS, label='red'),
            _case(HOLDS),
            _case(HOLDS, label=' '),
            _case(HOLDS, label=' blue\t'),
        ]
        self.assertEqual(
            condition.port_names({'mode': 'case', 'cases': cases}),
            ['red', 'Case 2', 'Case 3', 'blue', 'No match'],
        )

    def test_invalid_params(self) -> None:
        for cases, expected in (
            (None, ['No match']),
            ('red', ['No match']),
            (
                [1, {'label': 5}, {}],
                ['Case 1', 'Case 2', 'Case 3', 'No match'],
            ),
        ):
            with self.subTest(cases=cases):
                self.assertEqual(
                    condition.port_names({'mode': 'case', 'cases': cases}),
                    expected,
                )

    def test_step_ports_follow_the_params(self) -> None:
        self.assertEqual(
            condition.STEP.ports_for(
                {'mode': 'case', 'cases': [_case(HOLDS, label='red')]}
            ),
            ['red', 'No match'],
        )


class CaseEvaluateTestCase(unittest.TestCase):
    def test_match_inside_a_case(self) -> None:
        for match, expected in (('all', False), ('any', True)):
            with self.subTest(match=match):
                output = condition.evaluate(
                    _case_params(_case(HOLDS, FAILS, match=match))
                )
                self.assertIs(output.result, expected)

    def test_a_case_matches_all_by_default(self) -> None:
        output = condition.evaluate(_case_params(_case(HOLDS, FAILS)))
        self.assertFalse(output.result)

    def test_first_case_that_holds_wins(self) -> None:
        params = _case_params(
            _case(FAILS), _case(HOLDS, label='red'), _case(HOLDS)
        )
        output = condition.evaluate(params)
        self.assertTrue(output.result)
        self.assertEqual(output.case, 'red')
        self.assertEqual(condition.port(params, output), 1)

    def test_no_match(self) -> None:
        params = _case_params(_case(FAILS), _case(FAILS))
        output = condition.evaluate(params)
        self.assertFalse(output.result)
        self.assertIsNone(output.case)
        self.assertEqual(
            [case.label for case in output.cases], ['Case 1', 'Case 2']
        )
        self.assertEqual(condition.port(params, output), 2)

    def test_cases_after_a_match_are_not_evaluated(self) -> None:
        output = condition.evaluate(_case_params(_case(HOLDS), _case(BROKEN)))
        self.assertEqual([case.label for case in output.cases], ['Case 1'])

    def test_a_case_that_cannot_be_evaluated_fails(self) -> None:
        with self.assertRaises(condition.EvaluationError):
            condition.evaluate(_case_params(_case(FAILS), _case(BROKEN)))

    def test_ignore_case_applies_to_every_case(self) -> None:
        params = condition.Params.model_validate(
            {
                'mode': 'case',
                'ignore_case': True,
                'cases': [
                    _case(FAILS),
                    _case({'a': 'Prod', 'operator': 'equals', 'b': 'PROD'}),
                ],
            }
        )
        self.assertTrue(condition.evaluate(params).result)

    def test_output(self) -> None:
        output = condition.evaluate(
            _case_params(_case(FAILS, label='red'), _case(HOLDS))
        )
        self.assertEqual(
            output.model_dump(),
            {
                'result': True,
                'conditions': [],
                'case': 'Case 2',
                'cases': [
                    {
                        'label': 'red',
                        'match': 'all',
                        'result': False,
                        'conditions': [{**FAILS, 'result': False}],
                    },
                    {
                        'label': 'Case 2',
                        'match': 'all',
                        'result': True,
                        'conditions': [{**HOLDS, 'result': True}],
                    },
                ],
            },
        )


class MismatchTestCase(unittest.TestCase):
    def test_mismatch(self) -> None:
        for operator, side, types, expected in (
            ('greater_than', 'a', {'string'}, 'a number'),
            ('greater_than', 'b', {'integer'}, None),
            ('contains', 'a', {'integer'}, 'text or a list'),
            ('contains', 'a', {'array'}, None),
            ('contains', 'b', {'object'}, 'a single value'),
            ('matches', 'a', {'number'}, 'text'),
            ('equals', 'a', {'array'}, 'a single value'),
            ('equals', 'a', {'string', 'array'}, None),
            ('is_empty', 'a', {'object'}, None),
            ('greater_than', 'a', set(), None),
        ):
            with self.subTest(operator=operator, side=side, types=types):
                self.assertEqual(
                    condition.mismatch(operator, side, types), expected
                )


FIELDS = [
    {'name': 'count', 'type': 'integer'},
    {'name': 'label', 'type': 'string'},
    {
        'name': 'sender',
        'type': 'object',
        'fields': [{'name': 'email', 'type': 'string'}],
    },
]


def _issues(params: dict[str, typing.Any]) -> list[graph.ValidationIssue]:
    nodes = [
        {'id': 'start', 'type': 'manual', 'params': {}},
        {'id': 'pause', 'type': 'wait', 'params': {'duration': '1m'}},
        {
            'id': 'triage',
            'type': 'agent',
            'params': {
                'agent_id': 'a1',
                'instruction': 'Triage.',
                'output_fields': FIELDS,
            },
        },
        {'id': 'check', 'type': 'condition', 'params': params},
    ]
    wf_graph = graph.Graph.model_validate(
        {
            'nodes': [
                {
                    **n,
                    'key': n['id'],
                    'title': n['id'].title(),
                    'position': {'x': 0, 'y': 0},
                }
                for n in nodes
            ],
            'edges': [
                {'source': 'start', 'port': 0, 'target': 'pause'},
                {'source': 'pause', 'port': 0, 'target': 'triage'},
                {'source': 'triage', 'port': 0, 'target': 'check'},
            ],
        }
    )
    return validation.validate(wf_graph, graph.Settings()).issues


class ValidationTestCase(unittest.TestCase):
    def test_type_mismatch_is_a_warning(self) -> None:
        for a, operator, b in (
            ('{{ triage.result.label }}', 'greater_than', 5),
            ('{{ triage.result.count }}', 'contains', '1'),
            ('{{ pause.waited_seconds }}', 'matches', '^1'),
            ('{{ triage.result.sender }}', 'equals', 'x'),
            ('x', 'contains', '{{ triage.result.sender }}'),
            ('{{ triage.outcome }}', 'greater_than', 1),
        ):
            with self.subTest(a=a, operator=operator, b=b):
                issues = _issues(
                    {'conditions': [{'a': a, 'operator': operator, 'b': b}]}
                )
                self.assertEqual(
                    [(i.severity, i.code) for i in issues],
                    [('warning', 'condition_type_mismatch')],
                )
                self.assertEqual(issues[0].node_id, 'check')

    def test_no_warning(self) -> None:
        for a, operator, b in (
            ('{{ triage.result.count }}', 'greater_than', 5),
            ('{{ pause.waited_seconds }}', 'less_than', '60'),
            ('{{ triage.result.sender.email }}', 'ends_with', '.com'),
            ('{{ triage.result }}', 'is_empty', None),
            ('n{{ triage.result.count }}', 'contains', '1'),
            ('{{ trigger.count }}', 'contains', '1'),
            ('{{ triage.summary }}', 'contains', 'done'),
            ('{{ triage.result.nope }}', 'greater_than', 1),
        ):
            with self.subTest(a=a, operator=operator, b=b):
                issues = _issues(
                    {'conditions': [{'a': a, 'operator': operator, 'b': b}]}
                )
                self.assertNotIn(
                    'condition_type_mismatch', {i.code for i in issues}
                )

    def test_missing_b_is_an_error(self) -> None:
        issues = _issues({'conditions': [{'a': 'x', 'operator': 'equals'}]})
        self.assertEqual(
            [(i.severity, i.code) for i in issues],
            [('error', 'invalid_param')],
        )

    def test_an_empty_node_needs_configuration(self) -> None:
        for params, expected in (
            ({}, 'Check: conditions is required'),
            ({'mode': 'case'}, 'Check: cases is required'),
        ):
            with self.subTest(params=params):
                self.assertEqual(
                    [
                        (issue.severity, issue.code, issue.message)
                        for issue in _issues(params)
                    ],
                    [('warning', 'missing_param', expected)],
                )

    def test_condition_type_mismatch_names_the_row(self) -> None:
        row = {
            'a': '{{ pause.waited_seconds }}',
            'operator': 'matches',
            'b': '^1',
        }
        for params, expected in (
            ({'conditions': [HOLDS, row]}, 'condition 2'),
            (
                {
                    'mode': 'case',
                    'cases': [_case(HOLDS), _case(row, label='red')],
                },
                'case 2 (red), condition 1',
            ),
            (
                {'mode': 'case', 'cases': [_case(HOLDS, row)]},
                'case 1, condition 2',
            ),
            (
                {'mode': 'case', 'cases': [_case(row, label=' ')]},
                'case 1, condition 1',
            ),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(
                    [issue.message for issue in _issues(params)],
                    [
                        f'Check: {expected}: {row["a"]} is integer, and '
                        'matches needs text as a'
                    ],
                )
