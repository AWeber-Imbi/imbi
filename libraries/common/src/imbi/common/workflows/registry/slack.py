"""Slack: post a message to a Slack channel, or to a person, as the Imbi
bot."""

import re
import typing

import pydantic

from imbi.common.workflows import graph, step_type

#: A Slack channel id: ``C`` for a channel, ``G`` for an older private
#: channel.
CHANNEL_ID = re.compile(r'^[CG][A-Z0-9]{8,}$')

#: A channel id, or one plain reference. A rendered reference that is
#: not a channel id fails the step with ``invalid_params``.
_CHANNEL = rf'^(?:[CG][A-Z0-9]{{8,}}|{graph.REFERENCE})$'

#: The short id of a ticket: its prefix (ADR 0041) and its number.
SHORT_ID = r'[A-Z][A-Z0-9]{0,9}-[0-9]+'

#: The short id of an agent task (a ticket, ADR 0028), or one plain
#: reference. A rendered reference that
#: is not a short id fails the step with ``invalid_params``.
TICKET = rf'^(?:{SHORT_ID}|{graph.REFERENCE})$'

#: An email address, or one plain reference. A rendered reference that
#: is not an email address fails the step with ``invalid_params``.
_USER = rf'^(?:[^@\s{{}}]+@[^@\s{{}}]+|{graph.REFERENCE})$'

#: An email address, after rendering.
EMAIL = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')

MENTION = re.compile(r'<@([^@\s<>|]+@[^@\s<>|]+\.[^@\s<>|.]+)>')

#: The ``error`` of the Slack route when the person has no Slack
#: account, or the account is a bot. The step takes ``No Slack user``.
NO_SLACK_USER = 'no_slack_user'

#: The ``error`` of the Slack route when the team of the project has no
#: channel and the step has no fallback. The step takes ``No channel``.
NO_CHANNEL = 'no_channel'

#: The timestamp of a Slack message, which is its id in the channel.
MESSAGE_TS = re.compile(r'^[0-9]{10}\.[0-9]{6}$')

#: A message timestamp, or one plain reference. A reference that has
#: no value, or whose value is not a message timestamp, fails the step
#: with ``invalid_params``.
_THREAD_TS = rf'^(?:[0-9]{{10}}\.[0-9]{{6}}|{graph.REFERENCE})$'


#: The longest ``text`` that Slack accepts.
MAX_TEXT = 40000


class Params(pydantic.BaseModel):
    channel: str | None = pydantic.Field(
        default=None,
        pattern=_CHANNEL,
        description='Channel ID, for example C0123456789. Invite the '
        'Imbi bot to the channel first. Set this, user, or team_of.',
        json_schema_extra={'x-imbi-slack-channel': True},
    )
    user: str | None = pydantic.Field(
        default=None,
        pattern=_USER,
        description='A person to send the message to as a direct '
        'message: an email address, or a reference such as '
        '{{ trigger.assignee }}. With a ticket, the message goes in the '
        "person's thread for the ticket. Set this, channel, or team_of.",
    )
    team_of: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='A project id, or a reference such as '
        '{{ trigger.project }}. The message goes to the Slack channel '
        'of the team that owns the project. Set this, channel, or user.',
    )
    fallback_channel: str | None = pydantic.Field(
        default=None,
        pattern=_CHANNEL,
        description='Channel ID to use when the team of team_of has no '
        'Slack channel. Without it, the step posts nothing.',
        json_schema_extra={'x-imbi-slack-channel': True},
    )
    text: str = pydantic.Field(
        min_length=1,
        max_length=MAX_TEXT,
        description='The message, in Markdown. Templates are allowed. '
        'To mention a person, write their email address in <@ and >, for '
        'example <@{{ trigger.assignee }}>.',
    )
    ticket: str | None = pydantic.Field(
        default=None,
        pattern=TICKET,
        description='A ticket to show below the message: its title as a '
        'link, status, outcome, and project. With user, the message goes '
        "in the person's thread for the ticket, and only the first "
        'message of the thread shows the ticket. A short id, for example '
        'T-12, or a reference such as {{ trigger.task_id }}.',
    )
    thread_ts: str | None = pydantic.Field(
        default=None,
        pattern=_THREAD_TS,
        description='A message of the channel to reply to in a thread. '
        'Its timestamp, for example 1700000000.000100, or a reference '
        'such as {{ tell.ts }}. Only with channel.',
    )

    @pydantic.model_validator(mode='after')
    def _one_target(self) -> typing.Self:
        targets = (self.channel, self.user, self.team_of)
        if sum(target is not None for target in targets) != 1:
            raise ValueError('Set one of channel, user, or team_of')
        if self.fallback_channel is not None and self.team_of is None:
            raise ValueError('fallback_channel is only for team_of')
        if self.channel is None and self.thread_ts is not None:
            raise ValueError(
                'thread_ts is only for a channel; a message to a user '
                'goes in the thread of its ticket'
            )
        return self


class Output(pydantic.BaseModel):
    #: The channel id; for a ``user``, the direct message channel. Empty
    #: on the ``No Slack user`` and ``No channel`` ports.
    channel: str
    #: The timestamp of the message. ``None`` when an operator marked an
    #: unknown send done.
    ts: str | None
    permalink: str | None


def required_permissions(params: dict[str, typing.Any]) -> set[str]:
    """A step with a ticket reads an agent task."""
    return {'ticket:read'} if params.get('ticket') else set()


STEP = step_type.StepType(
    type='slack',
    category='action',
    label='Slack message',
    description='Posts a message to a Slack channel, or to a person as '
    'a direct message.',
    params=Params,
    output=Output,
    markdown_params=frozenset({'text'}),
    sample_output={
        'channel': 'C0123456789',
        'ts': '1700000000.000100',
        'permalink': 'https://example.slack.com/archives/C0123456789'
        '/p1700000000000100',
    },
    # New ports go last, so that the edges of saved steps stay.
    ports=('Posted', 'No Slack user', 'No channel'),
    side_effect=True,
    timeout_seconds=120,
    # Only ``slack_ratelimited`` and ``slack_lookup_failed`` are
    # retried: nothing posted.
    retries=3,
    required_permissions=required_permissions,
)
