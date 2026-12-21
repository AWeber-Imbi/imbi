"""Per-user UI preferences (Slack App Home PRD, section 6.1).

The ``preferences`` schema holds one row for each user and namespace.
It is a plain Postgres schema next to the graph: the declarative
``schemata.toml`` is applied on every start. The queries use the
connection of the graph pool, under :func:`lock_key`.
"""

import contextlib
import datetime
import enum
import pathlib
import typing
from collections import abc

import psycopg
import pydantic
from psycopg import rows
from psycopg.types import json as pg_json

from imbi.common import relational
from imbi.common.workflows.registry import schedule

SCHEMA = 'preferences'
SCHEMATA_PATH = pathlib.Path(__file__).parent / 'schemata.toml'

type Connection = psycopg.AsyncConnection[typing.Any]


class Namespace(enum.StrEnum):
    """The preference namespaces. Each has a model of its value."""

    availability = 'availability'
    slack_home = 'slack_home'
    shortcuts = 'shortcuts'
    ui = 'ui'


SectionKey = typing.Literal[
    'needs_attention',
    'my_tickets',
    'pull_requests',
    'merged_not_deployed',
    'release_drift',
    'my_projects',
    'agent_activity',
    'document_comments',
]

#: The default order of the Slack App Home sections.
DEFAULT_ORDER: tuple[SectionKey, ...] = typing.get_args(SectionKey)


class SlackHomeSection(pydantic.BaseModel):
    display: typing.Literal['expanded', 'collapsed', 'hidden'] = 'expanded'


class SlackHomePreferences(pydantic.BaseModel):
    """The layout of the Slack App Home tab of one user."""

    order: list[SectionKey] = pydantic.Field(
        default_factory=lambda: list(DEFAULT_ORDER)
    )
    sections: dict[SectionKey, SlackHomeSection] = pydantic.Field(
        default_factory=dict
    )
    hide_empty: bool = True
    max_items: typing.Literal[5, 10] = 5
    count_expanded_only: bool = False

    @pydantic.model_validator(mode='after')
    def _check_and_normalize(self) -> typing.Self:
        """Refuse a hidden ``needs_attention`` and a repeated order key.

        Add the keys that are not in ``order`` at the end, in the
        default order. A stored value is validated again on read, so a
        section added in a later release also gets its place.
        """
        section = self.sections.get('needs_attention')
        if section is not None and section.display == 'hidden':
            raise ValueError('needs_attention cannot be hidden')
        if len(set(self.order)) != len(self.order):
            raise ValueError('order must hold each section key once')
        missing: list[SectionKey] = [
            key for key in DEFAULT_ORDER if key not in self.order
        ]
        self.order.extend(missing)
        return self


class UiPreferences(pydantic.BaseModel):
    """The web UI layout of one user, in every browser."""

    #: The main navigation: the top bar or the sidebar.
    nav: typing.Literal['top', 'side'] = 'top'
    #: The sidebar shows icons only.
    rail: bool = False
    #: The status palette for the user's color vision. ``red_green``
    #: shows blue in place of green; ``blue_yellow`` shows violet in
    #: place of blue and a stronger red.
    color_vision: typing.Literal['default', 'red_green', 'blue_yellow'] = (
        'default'
    )
    #: The sidebar zone groups that the user closed.
    closed_groups: list[str] = pydantic.Field(
        default_factory=list, max_length=50
    )
    #: The Settings nav groups that are open, as ``<scope>.<group>``.
    settings_open_groups: list[str] = pydantic.Field(
        default_factory=list, max_length=50
    )


#: The most shortcuts in one organization.
MAX_SHORTCUTS = 20


class Shortcut(pydantic.BaseModel):
    #: An app path, such as ``/projects?team=platform``: one leading
    #: slash, so never ``//host`` or a scheme.
    href: str = pydantic.Field(pattern=r'^/([^/\\]|$)', max_length=2048)
    id: str = pydantic.Field(min_length=1, max_length=64)
    kind: typing.Literal['page', 'project', 'view']
    label: str = pydantic.Field(min_length=1, max_length=200)


class OrganizationShortcuts(pydantic.BaseModel):
    items: list[Shortcut] = pydantic.Field(
        default_factory=list, max_length=MAX_SHORTCUTS
    )
    mode: typing.Literal['icon', 'label'] = 'label'
    visible: bool = True


class ShortcutPreferences(pydantic.BaseModel):
    """The shortcuts of one user, by organization slug."""

    orgs: dict[str, OrganizationShortcuts] = pydantic.Field(
        default_factory=dict
    )


#: The most periods of time off of one person.
MAX_TIME_OFF = 50


class TimeOff(pydantic.BaseModel):
    """Days off, from ``start`` to ``end``, with both."""

    start: datetime.date
    end: datetime.date

    @pydantic.model_validator(mode='after')
    def _order(self) -> typing.Self:
        if self.end < self.start:
            raise ValueError('end must not be before start')
        return self


class AvailabilityPreferences(pydantic.BaseModel):
    """The working hours and time off of one person (PRD G3). The PM
    agent reads them. Agents work at all hours."""

    timezone: typing.Annotated[
        str, pydantic.AfterValidator(schedule.check_timezone)
    ] = 'UTC'
    #: The work days, 1 (Monday) to 7 (Sunday).
    days: list[typing.Annotated[int, pydantic.Field(ge=1, le=7)]] = (
        pydantic.Field(default_factory=lambda: [1, 2, 3, 4, 5], max_length=7)
    )
    start: datetime.time = datetime.time(9)
    end: datetime.time = datetime.time(17)
    time_off: list[TimeOff] = pydantic.Field(
        default_factory=list, max_length=MAX_TIME_OFF
    )

    @pydantic.model_validator(mode='after')
    def _hours(self) -> typing.Self:
        if self.start.tzinfo or self.end.tzinfo:
            raise ValueError('start and end are times in timezone')
        if self.end <= self.start:
            raise ValueError('end must be after start')
        self.days = sorted(set(self.days))
        return self


#: The model of the value of each namespace.
MODELS: dict[Namespace, type[pydantic.BaseModel]] = {
    Namespace.availability: AvailabilityPreferences,
    Namespace.shortcuts: ShortcutPreferences,
    Namespace.slack_home: SlackHomePreferences,
    Namespace.ui: UiPreferences,
}


class PreferencesWrite(pydantic.BaseModel):
    #: The value; the namespace's model in :data:`MODELS` validates it.
    value: dict[str, typing.Any]
    #: The stored version, or 0 when no value is stored yet.
    version: int = pydantic.Field(ge=0)


class PreferencesResponse(pydantic.BaseModel):
    #: The value, in the shape of the namespace's model in :data:`MODELS`.
    value: dict[str, typing.Any]
    version: int
    updated_at: datetime.datetime


def normalize(
    namespace: Namespace, value: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    """Validate ``value`` with the namespace's model and dump it.

    Raises:
        pydantic.ValidationError: ``value`` is not valid.

    """
    return MODELS[namespace].model_validate(value).model_dump(mode='json')


def lock_key(email: str) -> str:
    """Return the advisory lock key for the preferences of ``email``."""
    return f'imbi.api.preferences.{email}'


async def get(
    conn: Connection, email: str, namespace: Namespace
) -> dict[str, typing.Any] | None:
    """Return the stored row, or ``None``."""
    async with conn.cursor(row_factory=rows.dict_row) as cur:
        await cur.execute(
            'SELECT value, version, updated_at'
            ' FROM preferences.user_preferences'
            ' WHERE email = %s AND namespace = %s',
            (email, namespace.value),
        )
        return await cur.fetchone()


async def put(
    conn: Connection,
    email: str,
    namespace: Namespace,
    value: dict[str, typing.Any],
    version: int,
) -> dict[str, typing.Any] | None:
    """Write ``value`` if ``version`` is the stored version.

    Version 0 creates the row with version 1. Return the new row, or
    ``None`` when ``version`` is not the stored version.
    """
    async with conn.cursor(row_factory=rows.dict_row) as cur:
        if version == 0:
            await cur.execute(
                'INSERT INTO preferences.user_preferences'
                ' (email, namespace, value) VALUES (%s, %s, %s)'
                ' ON CONFLICT DO NOTHING'
                ' RETURNING value, version, updated_at',
                (email, namespace.value, pg_json.Jsonb(value)),
            )
        else:
            await cur.execute(
                'UPDATE preferences.user_preferences'
                ' SET value = %s, version = version + 1, updated_at = NOW()'
                ' WHERE email = %s AND namespace = %s AND version = %s'
                ' RETURNING value, version, updated_at',
                (pg_json.Jsonb(value), email, namespace.value, version),
            )
        return await cur.fetchone()


async def delete_user(conn: Connection, email: str) -> None:
    """Delete every row of ``email``."""
    await conn.execute(
        'DELETE FROM preferences.user_preferences WHERE email = %s',
        (email,),
    )


async def initialize() -> None:
    """Create the ``preferences`` schema and its table."""
    await relational.initialize(
        SCHEMA,
        relational.load_schemata(SCHEMATA_PATH),
        f'imbi.api.initialize.{SCHEMA}',
    )


@contextlib.asynccontextmanager
async def schema_lifespan() -> abc.AsyncGenerator[None]:
    """Apply the schema on startup."""
    await initialize()
    yield
