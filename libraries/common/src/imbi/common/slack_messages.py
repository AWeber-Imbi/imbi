"""The internal routes of imbi-slackbot that send Slack messages for
imbi-api, such as the message of a workflow ``slack`` step.

Only imbi-slackbot talks to Slack. imbi-api calls these routes with a
token from :func:`imbi.common.auth.core.create_slackbot_token`.

:data:`RESOLVE_PATH` only reads from Slack: imbi-api calls it before it
takes the idempotency key of the step, so a failure there posted
nothing and is retried. :data:`POST_PATH` posts: imbi-api calls it with
the key taken.

Errors of both routes have a ``detail`` of ``{'error': <code>}``:

- ``429 slack_ratelimited``: Slack refused with a rate limit. Nothing
  was posted.
- ``502 slack_unreachable`` (post only): the call to Slack failed, and
  Slack may have posted.
- ``503 slack_lookup_failed`` (resolve only): a lookup failed. Nothing
  was posted.
- ``503 slack_not_configured``: imbi-slackbot is not connected to Slack.
"""

import re

import pydantic

from imbi.common.workflows.registry import slack

RESOLVE_PATH = '/internal/slack/resolve'
POST_PATH = '/internal/slack/post'

_CHARS = r'[\\`*_~\[\]()#|]'
_MARKDOWN = re.compile(f'({_CHARS})')
_ESCAPED = re.compile(rf'\\({_CHARS})')


def escape_markdown(value: str) -> str:
    """Escape ``value`` for the Markdown text of a post, so that a value
    from a user, such as a ticket title, shows as plain text: not as a
    link, a heading, a quote, or a mention (issue #1613). It is
    :func:`slack.escape` with a backslash before each Markdown
    character."""
    return _MARKDOWN.sub(r'\\\1', slack.escape(value))


def unescape_markdown(value: str) -> str:
    """Remove the backslashes that :func:`escape_markdown` added, for
    example from an email in a mention, ``<@a\\_b@example.com>``."""
    return _ESCAPED.sub(r'\1', value)


class Ticket(pydantic.BaseModel):
    """The ticket that a direct message is about. The messages of one
    ticket to one person go in one thread
    (:mod:`imbi.common.slack_threads`)."""

    ticket_id: str
    short_id: str
    org_id: str


class ResolveRequest(pydantic.BaseModel):
    #: Markdown. Each ``<@email>`` becomes a mention of the Slack user
    #: of the email, or the bare email when there is no such user.
    text: str
    #: The email of the person of a direct message.
    user: str | None = None
    #: With ``user``: find the thread of the person for the ticket.
    ticket: Ticket | None = None


class Resolved(pydantic.BaseModel):
    #: The text with the mentions resolved.
    text: str
    #: With ``user``: the direct message channel, or ``None`` when the
    #: person has no Slack user, or the user is a bot or is deactivated.
    channel: str | None = None
    #: With ``user`` and ``ticket``: the thread of the person for the
    #: ticket in ``channel``, if there is one.
    thread_ts: str | None = None


class PostRequest(pydantic.BaseModel):
    channel: str
    #: Markdown. Text over Slack's Markdown limit is sent as more than
    #: one message.
    text: str
    thread_ts: str | None = None
    #: With ``user``: keep the thread of the message as the thread of
    #: the person for the ticket.
    ticket: Ticket | None = None
    user: str | None = None


class Result(pydantic.BaseModel):
    channel: str
    #: The timestamp of the first message. ``None`` when Slack refused
    #: it, or the text went to Slack as a file.
    ts: str | None = None
    permalink: str | None = None
    #: The Slack error code when Slack refused the first message, such
    #: as ``not_in_channel``. Nothing was posted.
    error: str | None = None
