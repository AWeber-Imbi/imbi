"""Slack message received trigger: a message in a Slack channel starts a
run.

imbi-slackbot reads the triggers of the organization of its workspace
and compares each message with them (:mod:`imbi.slackbot.
workflow_triggers`). It calls imbi-api only for a message that matches.
"""

import typing

import pydantic
import re2

from imbi.common.workflows import step_type

#: The step type, and the origin kind of the runs that it starts.
TYPE = 'slack_message'

#: Who can send the message. A ``bot`` is each app that posts, also a
#: Slack workflow or an incoming webhook.
Sender = typing.Literal['anyone', 'person', 'bot']

#: Where the message is: in the channel, or a reply in a thread.
Thread = typing.Literal['any', 'standalone', 'in_thread']


def compile_pattern(pattern: str) -> typing.Any:
    """Compile an RE2 pattern. RE2 runs in linear time, so a pattern
    cannot block the bot.

    Raises:
        ValueError: The pattern is not valid.

    """
    options = re2.Options()
    options.log_errors = False
    try:
        return re2.compile(pattern, options)
    except re2.error as error:
        raise ValueError(f'not a valid RE2 pattern: {error}') from error


def _not_blank(values: list[str]) -> list[str]:
    return [value.strip() for value in values if value.strip()]


def _names(values: list[str]) -> list[str]:
    """Remove the ``#`` of a channel name and the ``@`` of a person."""
    return _not_blank([value.strip().lstrip('#@') for value in values])


_Texts = typing.Annotated[list[str], pydantic.AfterValidator(_not_blank)]
Names = typing.Annotated[list[str], pydantic.AfterValidator(_names)]


class Params(pydantic.BaseModel):
    channels: Names = pydantic.Field(
        default=[],
        description='Start a run only for a message in one of these '
        'channels: names, for example #deploys, or channel IDs. Invite '
        'the Imbi bot to each channel. Empty means every public channel '
        'that the bot is in; a private channel must be in the list, and the '
        'person who activates the workflow must be a member of it.',
        json_schema_extra={'x-imbi-slack-channel': True},
    )
    sender: Sender = pydantic.Field(
        default='anyone',
        description='Start a run only for a message from a person, or only '
        'for a message from a bot. A bot is each app that posts. The Imbi '
        'bot never starts a run.',
    )
    users: Names = pydantic.Field(
        default=[],
        description='Start a run only for a message from one of these '
        'senders: the name of a person or a bot in Slack, the email '
        'address of an Imbi user, or a Slack ID. A person can change '
        'their name in Slack, so use an email address or an ID when it '
        'must be a certain person.',
    )
    thread: Thread = pydantic.Field(
        default='any',
        description='Start a run only for a standalone message, or only '
        'for a reply in a thread. The first message of a thread is '
        'standalone.',
    )
    contains_text: _Texts = pydantic.Field(
        default=[],
        description='Start a run only when the message contains one of '
        'these texts. Upper and lower case are the same.',
    )
    not_contains_text: _Texts = pydantic.Field(
        default=[],
        description='Start no run when the message contains one of these '
        'texts. Upper and lower case are the same.',
    )
    pattern: str | None = pydantic.Field(
        default=None,
        description='Start a run only when this regular expression (RE2) '
        'matches a part of the message. Start it with (?i) to ignore '
        'upper and lower case.',
    )

    @pydantic.field_validator('pattern')
    @classmethod
    def _check_pattern(cls, value: str | None) -> str | None:
        if not value:
            return None
        compile_pattern(value)
        return value

    @pydantic.model_validator(mode='after')
    def _one_filter(self) -> typing.Self:
        # sender, thread, and not_contains_text alone match too many
        # messages.
        if not (
            self.channels or self.users or self.contains_text or self.pattern
        ):
            raise ValueError(
                'Set at least one of channels, users, contains_text, or '
                'pattern'
            )
        return self


class Output(pydantic.BaseModel):
    #: The message event, as Slack sent it.
    message: dict[str, typing.Any]
    #: The text of the message, with the text of its blocks and
    #: attachments.
    text: str
    #: The channel ID.
    channel: str
    #: The name of the channel, without ``#``. ``None`` when Slack does
    #: not give it.
    channel_name: str | None = None
    #: ``person`` or ``bot``.
    sender: typing.Literal['person', 'bot']
    #: The Slack user ID of the sender. ``None`` for a bot without one.
    user: str | None = None
    #: The name of the sender in Slack. ``None`` when Slack does not give
    #: it.
    user_name: str | None = None
    #: The email of the sender. ``None`` when the sender is not an Imbi
    #: user of the organization.
    user_email: str | None = None
    #: The timestamp of the message, which is its id in the channel.
    ts: str
    #: The thread to reply in: the thread of the message, else the
    #: message.
    thread_ts: str
    #: Whether the message is a reply in a thread.
    in_thread: bool


STEP = step_type.StepType(
    type=TYPE,
    category='trigger',
    label='Slack message received',
    description='A message in a Slack channel starts a run.',
    params=Params,
    output=Output,
    sample_output={
        'message': {
            'type': 'message',
            'channel': 'C0123456789',
            'channel_type': 'channel',
            'user': 'U0123456789',
            'text': 'The deploy failed.',
            'ts': '1700000000.000100',
        },
        'text': 'The deploy failed.',
        'channel': 'C0123456789',
        'channel_name': 'deploys',
        'sender': 'person',
        'user': 'U0123456789',
        'user_name': 'Sample Person',
        'user_email': 'person@example.com',
        'ts': '1700000000.000100',
        'thread_ts': '1700000000.000100',
        'in_thread': False,
    },
    trigger=True,
)
