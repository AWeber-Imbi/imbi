"""Slack reaction added trigger: a reaction to a message in a Slack
channel starts a run.

imbi-slackbot compares each reaction with the triggers, as it does for a
message (:mod:`imbi.common.workflows.registry.slack_message`), and reads
the message from Slack only for a reaction that matches.
"""

import typing

import pydantic

from imbi.common.workflows import step_type
from imbi.common.workflows.registry import slack_message

#: The step type, and the origin kind of the runs that it starts.
TYPE = 'slack_reaction'


def emoji_name(value: str) -> str:
    """Return the name of an emoji without colons and skin tone."""
    return value.strip().strip(':').partition('::')[0].casefold()


def _emoji_names(values: list[str]) -> list[str]:
    names = [name for name in map(emoji_name, values) if name]
    if not names:
        raise ValueError('Set at least one emoji')
    return names


class Params(pydantic.BaseModel):
    reactions: typing.Annotated[
        list[str], pydantic.AfterValidator(_emoji_names)
    ] = pydantic.Field(
        description='Start a run only for one of these emoji: names, for '
        'example :ticket:. A skin tone makes no difference.',
    )
    channels: slack_message.Names = pydantic.Field(
        default=[],
        description='Start a run only for a message in one of these '
        'channels: names, for example #deploys, or channel IDs. Invite '
        'the Imbi bot to each channel. Empty means every public channel '
        'that the bot is in; a private channel must be in the list, and the '
        'person who activates the workflow must be a member of it.',
        json_schema_extra={'x-imbi-slack-channel': True},
    )
    users: slack_message.Names = pydantic.Field(
        default=[],
        description='Start a run only for a reaction from one of these '
        'people: a name in Slack, the email address of an Imbi user, or a '
        'Slack ID. A person can change their name in Slack, so use an '
        'email address or an ID when it must be a certain person.',
    )
    thread: slack_message.Thread = pydantic.Field(
        default='any',
        description='Start a run only for a reaction to a standalone '
        'message, or only to a reply in a thread. The first message of a '
        'thread is standalone.',
    )


class Output(slack_message.Output):
    """The message that has the reaction, and the reaction."""

    #: The name of the emoji, without colons and skin tone.
    reaction: str
    #: The Slack user ID of the person who reacted.
    reactor: str
    #: Their name in Slack. ``None`` when Slack does not give it.
    reactor_name: str | None = None
    #: Their email. ``None`` when they are not an Imbi user of the
    #: organization.
    reactor_email: str | None = None


STEP = step_type.StepType(
    type=TYPE,
    category='trigger',
    label='Slack reaction added',
    description='A reaction to a message in a Slack channel starts a run.',
    params=Params,
    output=Output,
    sample_output={
        **slack_message.STEP.sample_output,
        'reaction': 'ticket',
        'reactor': 'U9876543210',
        'reactor_name': 'Sample Reactor',
        'reactor_email': 'reactor@example.com',
    },
    trigger=True,
)
