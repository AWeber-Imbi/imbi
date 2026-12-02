"""Condition: compare values of earlier steps and take a port.

In boolean mode, the step takes ``True`` or ``False``. In case mode, it
takes the port of the first case that holds, else ``No match``.

A text template always renders to text, and a value that is one
reference renders to its type, so :func:`evaluate` coerces: numbers
compare as numbers, and text as text.
"""

import decimal
import typing
from collections import abc

import pydantic
import pydantic_core
import re2

from imbi.common.workflows import step_type

Operator = typing.Literal[
    'equals',
    'not_equals',
    'greater_than',
    'greater_or_equal',
    'less_than',
    'less_or_equal',
    'contains',
    'not_contains',
    'starts_with',
    'ends_with',
    'matches',
    'is_empty',
    'is_not_empty',
]
Side = typing.Literal['a', 'b']
Match = typing.Literal['all', 'any']
Mode = typing.Literal['boolean', 'case']
Value = (
    str | int | float | bool | list[typing.Any] | dict[str, typing.Any] | None
)

UNARY = frozenset({'is_empty', 'is_not_empty'})
NO_MATCH = 'No match'
LABEL_WHITESPACE = ' \t\n\r\f\v'

type _Fit = tuple[str, frozenset[str]]

_ANY: _Fit = (
    'any value',
    frozenset({'string', 'integer', 'number', 'boolean', 'array', 'object'}),
)
_SCALAR: _Fit = (
    'a single value',
    frozenset({'string', 'integer', 'number', 'boolean'}),
)
_NUMBER: _Fit = ('a number', frozenset({'integer', 'number'}))
_TEXT: _Fit = ('text', frozenset({'string'}))
_TEXT_OR_LIST: _Fit = ('text or a list', frozenset({'string', 'array'}))

FITS: dict[Operator, tuple[_Fit, _Fit]] = {
    'equals': (_SCALAR, _SCALAR),
    'not_equals': (_SCALAR, _SCALAR),
    'greater_than': (_NUMBER, _NUMBER),
    'greater_or_equal': (_NUMBER, _NUMBER),
    'less_than': (_NUMBER, _NUMBER),
    'less_or_equal': (_NUMBER, _NUMBER),
    'contains': (_TEXT_OR_LIST, _SCALAR),
    'not_contains': (_TEXT_OR_LIST, _SCALAR),
    'starts_with': (_TEXT, _SCALAR),
    'ends_with': (_TEXT, _SCALAR),
    'matches': (_TEXT, _SCALAR),
    'is_empty': (_ANY, _ANY),
    'is_not_empty': (_ANY, _ANY),
}


def mismatch(operator: Operator, side: Side, types: set[str]) -> str | None:
    """Return what ``side`` needs when a value of ``types`` cannot work.

    ``types`` are the JSON Schema types of the value. ``None`` when one
    of them fits, or when they are not known.
    """
    needs, fitting = FITS[operator][0 if side == 'a' else 1]
    return None if not types or types & fitting else needs


class EvaluationError(Exception):
    """A condition cannot be evaluated. ``code`` names the reason."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Condition(pydantic.BaseModel):
    a: Value = pydantic.Field(description='A value or a template.')
    operator: Operator
    b: Value = pydantic.Field(
        default=None,
        description='A value or a template. For matches, a regular '
        'expression.',
    )

    @pydantic.model_validator(mode='after')
    def _check_b(self) -> typing.Self:
        if 'b' not in self.model_fields_set and self.operator not in UNARY:
            raise ValueError(f'{self.operator} needs b')
        return self


_MATCH_DESCRIPTION = (
    'All: every condition must be true. Any: at least one must be true.'
)


class Group(pydantic.BaseModel):
    conditions: list[Condition] = pydantic.Field(min_length=1, max_length=10)
    match: Match = pydantic.Field(
        default='all', description=_MATCH_DESCRIPTION
    )


class Case(Group):
    label: str | None = pydantic.Field(
        default=None,
        max_length=40,
        description='The name of the port. Empty: Case 1, Case 2, and so on.',
    )

    @pydantic.field_validator('label')
    @classmethod
    def _check_label(cls, label: str | None) -> str | None:
        if label is not None and ('{{' in label or '{%' in label):
            raise ValueError('a label cannot use template syntax ({{ or {%)')
        return label


def trimmed_label(label: typing.Any) -> str:
    """Return ``label`` without whitespace around it, or ``''``."""
    return label.strip(LABEL_WHITESPACE) if isinstance(label, str) else ''


def _port_name(number: int, label: typing.Any) -> str:
    return trimmed_label(label) or f'Case {number}'


def _case_names(cases: list[Case]) -> list[str]:
    return [
        _port_name(number, case.label) for number, case in enumerate(cases, 1)
    ]


def _check_boolean(params: Params) -> None:
    if params.cases:
        raise ValueError('cases are for case mode')


def _check_case(params: Params) -> None:
    if params.conditions:
        raise ValueError('conditions are for boolean mode: put them in cases')
    names = _case_names(params.cases)
    if NO_MATCH in names:
        raise ValueError(f'{NO_MATCH} is the port when no case holds')
    duplicates = sorted({name for name in names if names.count(name) > 1})
    if duplicates:
        raise ValueError(
            f'cases need different labels: {", ".join(duplicates)}'
        )


class Params(pydantic.BaseModel):
    mode: Mode = pydantic.Field(
        default='boolean',
        description='Boolean: take True or False. Case: take the port of '
        'the first case that holds, else No match.',
    )
    conditions: list[Condition] = pydantic.Field(
        default_factory=list[Condition],
        validate_default=True,
        max_length=10,
        description='Boolean mode: 1 to 10 conditions.',
        json_schema_extra={'x-imbi-shown-when': {'mode': 'boolean'}},
    )
    match: Match = pydantic.Field(
        default='all',
        description=_MATCH_DESCRIPTION,
        json_schema_extra={'x-imbi-shown-when': {'mode': 'boolean'}},
    )
    cases: list[Case] = pydantic.Field(
        default_factory=list[Case],
        validate_default=True,
        max_length=20,
        description='Case mode: 1 to 20 cases, checked in order. Each '
        'case is a port.',
        json_schema_extra={'x-imbi-shown-when': {'mode': 'case'}},
    )
    ignore_case: bool = pydantic.Field(
        default=False,
        description='Treat uppercase and lowercase letters as the same '
        'when comparing text.',
    )

    @pydantic.field_validator('conditions', 'cases')
    @classmethod
    def _check_needed(
        cls, rows: list[typing.Any], info: pydantic.ValidationInfo
    ) -> list[typing.Any]:
        mode = info.data.get('mode', '')
        needed = {'boolean': 'conditions', 'case': 'cases'}.get(mode)
        if not rows and info.field_name == needed:
            raise pydantic_core.PydanticKnownError('missing')
        return rows

    @pydantic.model_validator(mode='after')
    def _check_mode(self) -> typing.Self:
        if self.mode == 'boolean':
            _check_boolean(self)
        else:
            _check_case(self)
        return self


class ConditionResult(pydantic.BaseModel):
    a: Value
    operator: Operator
    b: Value
    result: bool


class CaseResult(pydantic.BaseModel):
    label: str
    match: Match
    result: bool
    conditions: list[ConditionResult]


class Output(pydantic.BaseModel):
    result: bool
    conditions: list[ConditionResult] = []
    case: str | None = None
    cases: list[CaseResult] = []


def port_names(params: dict[str, typing.Any]) -> list[str]:
    """Return the ports of a node with ``params``, valid or not."""
    if params.get('mode') != 'case':
        return ['True', 'False']
    raw: typing.Any = params.get('cases')
    cases: list[typing.Any] = raw if isinstance(raw, list) else []
    labels = [
        typing.cast('dict[str, typing.Any]', case).get('label')
        if isinstance(case, dict)
        else None
        for case in cases
    ]
    return [
        *(_port_name(number, label) for number, label in enumerate(labels, 1)),
        NO_MATCH,
    ]


def _number(value: typing.Any) -> decimal.Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        number = decimal.Decimal(str(value))
    except decimal.InvalidOperation:
        return None
    return number if number.is_finite() else None


def _text(value: typing.Any, ignore_case: bool) -> str:
    text = '' if value is None else str(value)
    return text.casefold() if ignore_case else text


def _require_text(value: typing.Any) -> str:
    if not isinstance(value, str):
        raise EvaluationError('not_text')
    return value


def _compare(a: typing.Any, b: typing.Any) -> int:
    first, second = _number(a), _number(b)
    if first is None or second is None:
        raise EvaluationError('not_a_number')
    return (first > second) - (first < second)


def _equals(a: typing.Any, b: typing.Any, ignore_case: bool) -> bool:
    first, second = _number(a), _number(b)
    if first is not None and second is not None:
        return first == second
    fold = ignore_case or isinstance(a, bool) or isinstance(b, bool)
    return _text(a, fold) == _text(b, fold)


def _contains(a: typing.Any, b: typing.Any, ignore_case: bool) -> bool:
    if isinstance(a, list):
        items = typing.cast('list[typing.Any]', a)  # type: ignore[redundant-cast]
        return any(_equals(item, b, ignore_case) for item in items)
    return _text(b, ignore_case) in _text(_require_text(a), ignore_case)


def _starts_with(a: typing.Any, b: typing.Any, ignore_case: bool) -> bool:
    text = _text(_require_text(a), ignore_case)
    return text.startswith(_text(b, ignore_case))


def _ends_with(a: typing.Any, b: typing.Any, ignore_case: bool) -> bool:
    text = _text(_require_text(a), ignore_case)
    return text.endswith(_text(b, ignore_case))


def _matches(a: typing.Any, b: typing.Any, ignore_case: bool) -> bool:
    text = _require_text(a)
    options = re2.Options()
    options.log_errors = False
    options.case_sensitive = not ignore_case
    try:
        pattern = re2.compile(_text(b, False), options)
    except re2.error as error:
        raise EvaluationError('invalid_pattern') from error
    return pattern.search(text) is not None


def _is_empty(a: typing.Any, _b: typing.Any, _ignore_case: bool) -> bool:
    return a is None or (isinstance(a, str | list | dict) and not a)


_TESTS: dict[Operator, abc.Callable[[typing.Any, typing.Any, bool], bool]] = {
    'equals': _equals,
    'not_equals': lambda a, b, ignore_case: not _equals(a, b, ignore_case),
    'greater_than': lambda a, b, _: _compare(a, b) > 0,
    'greater_or_equal': lambda a, b, _: _compare(a, b) >= 0,
    'less_than': lambda a, b, _: _compare(a, b) < 0,
    'less_or_equal': lambda a, b, _: _compare(a, b) <= 0,
    'contains': _contains,
    'not_contains': lambda a, b, ignore_case: not _contains(a, b, ignore_case),
    'starts_with': _starts_with,
    'ends_with': _ends_with,
    'matches': _matches,
    'is_empty': _is_empty,
    'is_not_empty': lambda a, b, _: not _is_empty(a, b, False),
}


def _evaluate_group(
    conditions: list[Condition], match: Match, ignore_case: bool
) -> tuple[bool, list[ConditionResult]]:
    results = [
        ConditionResult(
            a=row.a,
            operator=row.operator,
            b=row.b,
            result=_TESTS[row.operator](row.a, row.b, ignore_case),
        )
        for row in conditions
    ]
    held = [row.result for row in results]
    return (all(held) if match == 'all' else any(held)), results


def evaluate(params: Params) -> Output:
    """Return the result of the step and of the conditions it checked.

    In boolean mode, every condition. In case mode, every condition of
    each case up to the first that holds.

    Raises:
        EvaluationError: A condition cannot be evaluated:
            ``not_a_number``, ``not_text``, or ``invalid_pattern``.

    """
    if params.mode == 'boolean':
        result, conditions = _evaluate_group(
            params.conditions, params.match, params.ignore_case
        )
        return Output(result=result, conditions=conditions)
    cases: list[CaseResult] = []
    for name, case in zip(
        _case_names(params.cases), params.cases, strict=True
    ):
        result, conditions = _evaluate_group(
            case.conditions, case.match, params.ignore_case
        )
        cases.append(
            CaseResult(
                label=name,
                match=case.match,
                result=result,
                conditions=conditions,
            )
        )
        if result:
            return Output(result=True, case=name, cases=cases)
    return Output(result=False, cases=cases)


def port(params: Params, output: Output) -> int:
    """Return the index of the port that ``output`` takes."""
    if params.mode == 'boolean':
        return 0 if output.result else 1
    names = _case_names(params.cases)
    return len(names) if output.case is None else names.index(output.case)


STEP = step_type.StepType(
    type='condition',
    category='logic',
    label='Condition',
    description='Compares values. Boolean mode takes the True or the '
    'False port. Case mode takes the port of the first case that holds, '
    'else No match.',
    params=Params,
    output=Output,
    sample_output={
        'result': True,
        'conditions': [
            {
                'a': 'production',
                'operator': 'equals',
                'b': 'production',
                'result': True,
            }
        ],
        'case': None,
        'cases': [],
    },
    ports=('True', 'False'),
    port_names=port_names,
    timeout_seconds=10,
)
