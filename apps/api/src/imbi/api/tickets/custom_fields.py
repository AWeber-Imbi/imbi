"""The custom fields of tickets, which ``Ticket`` blueprints define.

A ``Ticket`` blueprint applies to a ticket when its filter matches the
type, the priority, the labels, and the initiative of the ticket. Its
properties are the custom fields of the ticket. A create must give each
required field that has no default; a ``PATCH`` checks only the fields
that it sends. A value whose field stops matching stays in the row.
"""

import typing
from collections import abc

import pydantic

from imbi.api import blueprint_attributes, blueprint_sections, blueprint_values
from imbi.api.tickets import stages
from imbi.common import blueprints, graph, models


async def all_blueprints(db: graph.Graph) -> list[models.Blueprint]:
    """Return the enabled ``Ticket`` blueprints, by priority."""
    return await db.match(
        models.Blueprint,
        {'type': 'Ticket', 'enabled': True},
        order_by='priority',
    )


def matching(
    candidates: abc.Iterable[models.Blueprint],
    type: str,
    priority: str,
    labels: abc.Sequence[str],
    initiative: str | None,
) -> list[models.Blueprint]:
    """Return the blueprints of ``candidates`` that match a ticket, in
    their order. ``initiative`` is the key of its initiative."""
    context: dict[str, str | list[str]] = {
        'ticket_type': type,
        'priority': priority,
        'label': list(labels),
        'initiative': [initiative] if initiative else [],
    }
    return [
        bp
        for bp in candidates
        if bp.kind == 'node' and blueprints.matches_filter(bp, context)
    ]


def initiative_key(ticket: abc.Mapping[str, typing.Any]) -> str | None:
    """Return the key of the initiative of a ticket row."""
    initiative: dict[str, typing.Any] = ticket.get('initiative') or {}
    return initiative.get('key')


async def matched(
    db: graph.Graph,
    type: str,
    priority: str,
    labels: abc.Sequence[str],
    initiative: str | None,
) -> list[models.Blueprint]:
    """Return the enabled ``Ticket`` blueprints that match a ticket,
    by priority."""
    return matching(
        await all_blueprints(db), type, priority, labels, initiative
    )


async def for_new(
    db: graph.Graph,
    type: str,
    priority: str,
    labels: abc.Sequence[str],
    initiative: str | None,
    values: dict[str, typing.Any],
    *,
    process: bool = False,
) -> dict[str, typing.Any]:
    """Return the clean custom fields of a new ticket, with the defaults
    of the blueprints that match it, or raise 422 (see
    :func:`blueprint_values.validate`). ``process``: see
    :func:`validate`."""
    return validate(
        await matched(db, type, priority, labels, initiative),
        values,
        partial=False,
        process=process,
    )


def validate(
    matches: list[models.Blueprint],
    values: dict[str, typing.Any],
    *,
    partial: bool,
    process: bool,
) -> dict[str, typing.Any]:
    """Return the clean values; see :func:`blueprint_values.validate`.
    ``process``: the ticket follows a process, whose table and not a
    blueprint says which stages there are (ADR 0039)."""
    if not process:
        return blueprint_values.validate(matches, values, partial=partial)
    rest, _ = stages.split(values)
    clean = blueprint_values.validate(
        matches, rest, partial=partial, skip=stages.FIELD
    )
    if stages.FIELD in values:
        clean[stages.FIELD] = values[stages.FIELD]
    return clean


async def declared_values(
    db: graph.Graph,
    type: str,
    priority: str,
    labels: abc.Sequence[str],
    initiative: str | None,
    values: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    """Return the values whose keys the blueprints that match a ticket
    declare now. A hidden value (no matching blueprint declares its
    key) is dropped, so a copy of the values does not fail the check."""
    keys = {
        name
        for bp in await matched(db, type, priority, labels, initiative)
        for name in bp.json_schema.properties or {}
    }
    return {k: v for k, v in values.items() if k in keys}


async def filterable(
    db: graph.Graph,
) -> dict[str, blueprint_attributes.FilterableAttribute]:
    """Return the custom fields of every ``Ticket`` blueprint that the
    list can filter on."""
    return blueprint_attributes.resolve(await all_blueprints(db), None)


def sections(
    matches: list[models.Blueprint],
) -> list[blueprint_sections.BlueprintSection]:
    """Return the schema sections of the blueprints."""
    return [
        section
        for bp in matches
        if (section := blueprint_sections.build_section(bp, 'ticket'))
    ]


class SummaryField(pydantic.BaseModel):
    """The value of a summary field of a ticket: a custom field whose
    property has ``"x-ui": {"summary": true}``. ``type``, ``format``,
    ``minimum``, ``maximum``, ``x-ui``, and ``x-display`` are those of
    the property, so a client colors and formats the value as it does
    the field."""

    model_config = pydantic.ConfigDict(
        populate_by_name=True, serialize_by_alias=True
    )

    key: str
    title: str
    value: typing.Any
    type: str | None = None
    format: str | None = None
    minimum: float | None = None
    maximum: float | None = None
    x_ui: dict[str, typing.Any] = pydantic.Field(
        default_factory=dict, alias='x-ui', serialization_alias='x-ui'
    )
    x_display: dict[str, typing.Any] = pydantic.Field(
        default_factory=dict,
        alias='x-display',
        serialization_alias='x-display',
    )


type _Definitions = dict[str, blueprint_sections.BlueprintSectionProperty]


class Summaries:
    """The summary fields of tickets, from one read of the ``Ticket``
    blueprints. The fields of each distinct type, priority, labels, and
    initiative are resolved once."""

    def __init__(self, candidates: list[models.Blueprint]) -> None:
        self._candidates = candidates
        self._cache: dict[
            tuple[str, str, frozenset[str], str | None], _Definitions
        ] = {}

    def _definitions(
        self,
        type: str,
        priority: str,
        labels: abc.Sequence[str],
        initiative: str | None,
    ) -> _Definitions:
        key = (type, priority, frozenset(labels), initiative)
        if key not in self._cache:
            # A later blueprint overrides an earlier one for a field,
            # which keeps the place of its first declaration.
            found: _Definitions = {}
            for bp in matching(
                self._candidates, type, priority, labels, initiative
            ):
                for name, prop in (bp.json_schema.properties or {}).items():
                    found[name] = blueprint_sections.section_property(prop)
            self._cache[key] = {
                name: prop
                for name, prop in found.items()
                if prop.x_ui.get('summary') is True
            }
        return self._cache[key]

    def of(self, ticket: abc.Mapping[str, typing.Any]) -> list[SummaryField]:
        """Return the summary fields of a ticket row that have a value,
        in blueprint order."""
        values: dict[str, typing.Any] = ticket.get('custom_fields') or {}
        return [
            SummaryField.model_validate(
                {
                    'key': name,
                    'title': prop.title or name,
                    'value': values[name],
                    'type': prop.type,
                    'format': prop.format,
                    'minimum': prop.minimum,
                    'maximum': prop.maximum,
                    'x-ui': prop.x_ui,
                    'x-display': prop.x_display,
                }
            )
            for name, prop in self._definitions(
                ticket['type'],
                ticket['priority'],
                ticket['labels'] or [],
                initiative_key(ticket),
            ).items()
            if values.get(name) not in (None, '', [])
        ]


async def summaries(db: graph.Graph) -> Summaries:
    """Return the resolver of the summary fields of tickets."""
    return Summaries(await all_blueprints(db))
