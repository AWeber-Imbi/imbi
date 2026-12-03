"""The checks of a start through a manual trigger (ADR 0021).

A person starts a manual trigger with ``POST .../runs``, and a
``run_workflow`` step starts one through the engine-only route of the
step. Both find the trigger, check its ``who``, and check the inputs
with these functions, which raise :class:`Refused`. The step route
also converts the strings that a template rendered to the types of the
trigger's inputs.
"""

import math
import re
import typing
from collections import abc

from imbi.common import graph
from imbi.common.workflows import graph as wf

_TEAM_MEMBER_QUERY: typing.LiteralString = """
MATCH (u:User {{email: {email}}})-[:MEMBER_OF]->(t:Team {{id: {team}}})
WHERE coalesce(u.is_active, true)
RETURN u.email AS email
"""

_ADMIN_QUERY: typing.LiteralString = """
MATCH (u:User {{email: {email}}})
RETURN u.is_admin AS is_admin, u.is_active AS is_active
"""

_INPUT_TYPES: dict[str, tuple[type, ...]] = {
    'string': (str,),
    'text': (str,),
    'number': (int, float),
    'boolean': (bool,),
}

Input = str | int | float | bool

_NUMBER = re.compile(
    r'[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?'
)
_NOT_INTEGER = re.compile(r'[.eE]')


class Refused(Exception):
    """A start through a manual trigger is refused.

    ``code`` is the error code of the ``run_workflow`` step route.
    """

    code: typing.ClassVar[str]


class NoManualTrigger(Refused):
    code = 'no_manual_trigger'


class Forbidden(Refused):
    code = 'forbidden'


class PrincipalUnavailable(Refused):
    code = 'principal_unavailable'


class InvalidInputs(Refused):
    code = 'invalid_inputs'

    def __init__(self, errors: list[str]) -> None:
        super().__init__('; '.join(errors))
        self.errors = errors


def manual_trigger(wf_graph: wf.Graph, node_id: str | None) -> wf.Node:
    """Return the manual trigger ``node_id``, or the only one.

    Raises:
        NoManualTrigger: No such trigger, or more than one and
            ``node_id`` is ``None``.

    """
    manual = [n for n in wf_graph.nodes if n.type == 'manual']
    if node_id is not None:
        manual = [n for n in manual if n.id == node_id]
    if len(manual) != 1:
        raise NoManualTrigger(
            'Name the manual trigger to start'
            if manual
            else 'The active version has no such manual trigger'
        )
    return manual[0]


async def check_who(
    db: graph.Graph,
    trigger: wf.Node,
    owner_team_id: str,
    principal: str,
    is_admin: bool,
    action: str = 'start',
) -> None:
    """Apply the ``who`` parameter of the trigger to ``principal``.

    A trigger without ``who`` (schedule, webhook) allows the owner team.

    Only an active member of the owner team passes ``owner_team``.

    Raises:
        Forbidden: ``who`` does not include ``principal``.

    """
    who = trigger.params.get('who', 'owner_team')
    if is_admin or who == 'anyone':
        return
    if who == 'owner_team' and await db.execute(
        _TEAM_MEMBER_QUERY,
        {'email': principal, 'team': owner_team_id},
        ['email'],
    ):
        return
    raise Forbidden(f'Only {who.replace("_", " ")} can {action} this workflow')


async def is_admin(db: graph.Graph, email: str) -> bool:
    """Return whether ``email`` is an active admin."""
    records = await db.execute(
        _ADMIN_QUERY, {'email': email}, ['is_admin', 'is_active']
    )
    return bool(records) and (
        graph.parse_agtype(records[0]['is_active']) is not False
        and graph.parse_agtype(records[0]['is_admin']) is True
    )


async def check_principal(db: graph.Graph, principal: str) -> bool:
    """Make sure that ``principal`` is an active Imbi user, so that a
    child step refuses a missing or deactivated person with its own
    code, not ``forbidden``. Return whether the user is an admin.

    Raises:
        PrincipalUnavailable: No user ``principal``, or the user is
            not active.

    """
    records = await db.execute(
        _ADMIN_QUERY, {'email': principal}, ['is_admin', 'is_active']
    )
    if not records:
        raise PrincipalUnavailable(f'{principal} is not an Imbi user')
    if graph.parse_agtype(records[0]['is_active']) is False:
        raise PrincipalUnavailable(f'{principal} is not an active user')
    return graph.parse_agtype(records[0]['is_admin']) is True


def _convert(kind: str, value: object) -> object:
    """Return ``value`` as a ``number`` or ``boolean`` when it is a
    string that is one, else ``value``.

    A number is an optional sign, ASCII digits, and an optional
    fraction and exponent, with nothing around it. A boolean is
    ``true`` or ``false`` in any case, with nothing around it.
    """
    if not isinstance(value, str):
        return value
    if kind == 'boolean' and value.lower() in ('true', 'false'):
        return value.lower() == 'true'
    if kind != 'number' or not _NUMBER.fullmatch(value):
        return value
    if not _NOT_INTEGER.search(value):
        try:
            return int(value)
        except ValueError:
            return value
    number = float(value)
    return number if math.isfinite(number) else value


def check_inputs(
    trigger: wf.Node,
    inputs: abc.Mapping[str, object],
    *,
    convert: bool = False,
) -> dict[str, Input]:
    """Return the inputs. Every declared input is required and typed.
    Others are refused.

    With ``convert``, a string for a ``number`` or ``boolean`` input
    is converted when it parses as one.

    Raises:
        InvalidInputs: An input is missing, unknown, or of the wrong
            type.

    """
    declared = {
        str(i['name']): str(i.get('type', 'string'))
        for i in trigger.params.get('inputs', [])
    }
    errors = [f'Unknown input {n!r}' for n in sorted(inputs.keys() - declared)]
    checked: dict[str, Input] = {}
    for name, kind in declared.items():
        if name not in inputs:
            errors.append(f'Input {name!r} is required')
            continue
        value = _convert(kind, inputs[name]) if convert else inputs[name]
        if not isinstance(value, _INPUT_TYPES[kind]) or (
            kind == 'number' and isinstance(value, bool)
        ):
            errors.append(f'Input {name!r} must be a {kind}')
            continue
        checked[name] = typing.cast(Input, value)
    if errors:
        raise InvalidInputs(errors)
    return checked
