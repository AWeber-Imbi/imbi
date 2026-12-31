"""Post ticket requests that wait on a person to Slack, as forms.

imbi-api adds each new request of a ticket (ADR 0020) to
:data:`imbi.common.valkey.TICKET_REQUESTS_STREAM`. This module reads
the stream and posts a slackwright form with the same choices as the
"Waiting on you" box of the ticket in the UI. It sends the form as a
direct message to ``recipient``, the person on the ticket. When that
fails, it posts the form to ``slack_channel``. When the request is still
open after the agent's response SLA, the imbi-api sweeper adds the
entry again with ``escalation`` set, and the form goes to the channel.

The ids of the posted messages are kept in Valkey. When a person
resolves the request, in the UI or in Slack, imbi-api adds an entry with
``resolved`` set, and each message changes to show the decision.

A submission resolves the request through imbi-api as the Slack user
who answered. The API checks ``ticket:resolve`` and records the
``slack`` channel, the same as for an answer in the UI.

An entry with ``handoff`` set is not a request: it tells the person
that a ticket was handed to them (:mod:`imbi.slackbot.handoffs`).
An entry with ``swarm_run`` set is not a request either: it tells the
owner team of a swarm, in ``slack_channel``, that a run finished or
paused (:func:`post_swarm_run`).
An entry with ``handoff`` set and no ``recipient`` tells a team, in
``slack_channel``, that a ticket waits for a person and nobody has it.
An entry with ``proposal`` set is a proposal of the PM agent that waits
for a person. ``short_id`` and ``ticket_title`` are the key and the name
of its initiative. The form accepts or rejects the whole proposal. A
proposal that the message cannot show in full gets no form, only a
notice that links to it.

"""

from __future__ import annotations

import logging
import re
import secrets
import time
import typing

import aiohttp
import httpx
import orjson
import pydantic
from slack_sdk import errors
from slackwright import forms, render

from imbi.common import valkey
from imbi.slackbot import (
    blocks,
    code_channels,
    handoffs,
    identity,
    links,
    streams,
)

SlackClient = typing.Any
type Entry = dict[str, typing.Any]

LOGGER = logging.getLogger(__name__)

GROUP = 'imbi-slackbot'
#: The key of the ticket request in the metadata of its form.
METADATA_KEY = 'ticket_request'
APPROVE = 'Approve'
REJECT = 'Reject'
#: The choice that approves a proposal of the PM agent, as in the UI.
ACCEPT = 'Accept'
#: The most options that a select and a radio take.
_MAX_OPTIONS = 100
_MAX_RADIO = 10
_MAX_OPTION_LENGTH = 75
_MAX_INTRO = 2000
_CHANNEL_ID = re.compile(r'^[CG][A-Z0-9]+$')
#: Slack errors that mean the bot cannot post to the channel.
_NO_CHANNEL = frozenset({'channel_not_found', 'is_archived', 'not_in_channel'})
# Slack can send the message and then return one of these errors.
_AMBIGUOUS = frozenset({'internal_error', 'fatal_error'})

_PAGE_SIZE = 200
#: Seconds before a channel name that was not found is looked up again.
_MISS_TTL = 900
#: Seconds that the ids of the messages of a request are kept.
_MESSAGES_TTL = 30 * 86400
#: The most times that a message of a resolved request is updated.
_CLOSE_TRIES = 5
#: Seconds that one consumer holds the close of a request. More than
#: ``streams.CLAIM_IDLE_MS``, after which a slow close is claimed again.
_CLOSE_LOCK_TTL = 120
#: Delete the close lock only when it holds the token of this close. A
#: close that ran longer than the lock must not delete the lock of the
#: next close.
_UNLOCK = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""
#: Keeps the position where ``GROUP``, the shared group of an earlier
#: slackbot, stopped, for the workspaces that start after the migration.
_MIGRATED_KEY = f'{valkey.TICKET_REQUESTS_STREAM}:migrated'
#: Return the start of a new workspace group. The first time, when
#: ``GROUP`` exists, add its pending entries to the stream again, so that
#: the new groups read them, and keep its position in ``_MIGRATED_KEY``.
#: ``GROUP`` is not removed: an earlier bot that still runs during a
#: rolling upgrade creates a removed group again at ``0`` and posts
#: every request of the stream again. One script, so that two bots do
#: not migrate at the same time.
#: ponytail: only the first 1000 pending entries are added again.
_MIGRATE = """
local start = redis.call('GET', KEYS[2])
if start then return start end
if redis.call('EXISTS', KEYS[1]) == 1 then
  for _, g in ipairs(redis.call('XINFO', 'GROUPS', KEYS[1])) do
    local info = {}
    for i = 1, #g, 2 do info[g[i]] = g[i + 1] end
    if info['name'] == ARGV[1] then
      start = info['last-delivered-id']
      local pending = redis.call('XPENDING', KEYS[1], ARGV[1], '-', '+', 1000)
      for _, p in ipairs(pending) do
        for _, e in ipairs(redis.call('XRANGE', KEYS[1], p[1], p[1])) do
          redis.call('XADD', KEYS[1], '*', unpack(e[2]))
        end
      end
      redis.call('SET', KEYS[2], start)
    end
  end
end
return start or '0'
"""
#: Slack errors that mean the message cannot be updated again.
_GONE = frozenset(
    {
        'cant_update_message',
        'channel_not_found',
        'is_archived',
        'message_not_found',
        'not_in_channel',
    }
)


class _Retry(streams.Retry):
    """Some messages of a resolved request were not updated, or the
    organization of the workspace was not found. Do not ack the entry,
    so that it is claimed again after ``streams.CLAIM_IDLE_MS``."""


async def _workspace_org_slug() -> str | None:
    """Return the organization of the workspace; a failed lookup is
    tried again later."""
    try:
        return await identity.workspace_org_slug()
    except Exception as err:
        raise _Retry(f'workspace organization lookup failed: {err}') from err


#: Channel ids by name. ponytail: a found channel never expires; a
#: renamed channel needs a restart.
_channels: dict[str, str] = {}
#: Names that were not found, with the time to look them up again.
_misses: dict[str, float] = {}


async def consume(slack: SlackClient, runtime: forms.Runtime) -> None:
    """Post the requests of the stream until the task is cancelled."""

    async def handle(value: Entry) -> None:
        # A resolved entry has no org_slug; its close finds only the
        # messages that this workspace posted.
        if value.get('resolved'):
            await close(slack, value)
        elif value.get('handoff'):
            await _hand_off(slack, value)
        # The bot of the other workspace posts it.
        elif value.get('org_slug') != await _workspace_org_slug():
            LOGGER.info(
                'Skipping a request of organization %s', value.get('org_slug')
            )
        elif value.get('swarm_run'):
            await post_swarm_run(slack, value)
        elif value.get('code_channel'):
            await code_channels.start(slack, value)
        else:
            await post(slack, runtime, value)

    # With one shared group, a bot acks a request of another workspace,
    # and the bot of that workspace never posts it. A claimed entry can
    # post a second form for the request.
    await streams.consume(
        valkey.TICKET_REQUESTS_STREAM,
        f'{GROUP}:{identity.team_id()}',
        'request',
        handle,
        _create_group,
    )


async def _hand_off(slack: SlackClient, entry: Entry) -> None:
    """Send a handoff entry when it is of the organization of the
    workspace; the bot of the other workspace sends it."""
    try:
        org_id = await identity.workspace_org_id()
        org_slug = await identity.workspace_org_slug()
    except Exception as err:
        raise _Retry(f'workspace organization lookup failed: {err}') from err
    if org_slug is None or entry.get('org_id') != org_id:
        LOGGER.info(
            'Skipping a handoff of organization %s', entry.get('org_id')
        )
        return
    if entry['recipient'] is None:
        await _post_notice(
            slack,
            entry.get('slack_channel'),
            entry['short_id'],
            markdown_text=handoffs.message(entry, org_slug),
        )
        return
    try:
        await handoffs.post(slack, entry, org_slug)
    except handoffs.NotSent as err:
        raise _Retry(
            f'handoff of {entry["short_id"]} not sent: {err}'
        ) from err


async def _create_group(client: typing.Any, group: str) -> None:
    """Create the consumer group of the workspace where ``GROUP``, the
    shared group of an earlier slackbot, stopped, else at the start of
    the stream, so that no request is posted twice or skipped."""
    stream = valkey.TICKET_REQUESTS_STREAM
    start = await client.eval(_MIGRATE, 2, stream, _MIGRATED_KEY, GROUP)
    try:
        await client.xgroup_create(stream, group, id=start, mkstream=True)
    except Exception as err:
        if 'BUSYGROUP' not in str(err):
            raise


async def post(
    slack: SlackClient, runtime: forms.Runtime, entry: Entry
) -> None:
    """Send the form of ``entry`` to the person on the ticket, or post
    it to the team channel for an escalation or a failed message."""
    resolved = await _resolved(entry)
    if resolved:
        # The request is resolved, for example when this is the retry of
        # a post whose close was not added. Do not post a second form.
        # Add the close, so that it closes the forms that were posted.
        await _add_close(entry, resolved)
        return
    recipient = None
    if not entry.get('escalation'):
        if await _post_to_code_channel(slack, runtime, entry):
            return
        # An entry from an earlier imbi-api has ``owner``, not
        # ``recipient``. With no person, the form goes to the channel.
        recipient = entry.get('recipient') or entry.get('owner')
    if recipient:
        # A SlackApiError on an HTTP 200 is a definite rejection, so the
        # channel post cannot duplicate the message. The ambiguous
        # errors, a response that is not HTTP 200 (for example a 502
        # from a gateway), and other errors, such as a timeout, are
        # raised: Slack can have sent the message.
        try:
            direct = await _direct_channel(slack, recipient)
            await _post_form(slack, runtime, entry, direct)
        except errors.SlackApiError as err:
            response: typing.Any = err.response
            if (
                getattr(response, 'status_code', 200) != 200
                or response.get('error') in _AMBIGUOUS
            ):
                raise
            LOGGER.info(
                'Cannot message %s (%s); posting %s to the channel',
                recipient,
                response.get('error'),
                entry['short_id'],
            )
        else:
            return
    name = entry.get('slack_channel')
    channel = await _find_channel(slack, name, entry['short_id'])
    if not channel:
        return
    try:
        await _post_form(slack, runtime, entry, channel)
    except aiohttp.ClientConnectorError as err:
        raise _Retry(f'no connection for {entry["short_id"]}') from err
    except errors.SlackApiError as err:
        response = err.response
        # A definite rejection, as in _post_notice().
        if getattr(response, 'status_code', 200) == 429:
            raise _Retry(f'Slack rate limit for {entry["short_id"]}') from err
        if response.get('error') not in _NO_CHANNEL:
            raise
        LOGGER.warning(
            'Cannot post to Slack channel %r for %s: %s',
            name,
            entry['short_id'],
            response.get('error'),
        )


async def post_swarm_run(slack: SlackClient, entry: Entry) -> None:
    """Post the notice of a swarm run that finished or paused to the
    channel of the owner team."""
    await _post_notice(
        slack,
        entry.get('slack_channel'),
        f'run {entry["run_id"]}',
        text=f'Swarm run {blocks.escape(entry["state"])}',
        blocks=swarm_run_blocks(entry),
    )


async def _post_notice(
    slack: SlackClient,
    name: str | None,
    what: str,
    **message: typing.Any,
) -> None:
    """Post ``message`` about ``what`` to the channel ``name``."""
    channel = await _find_channel(slack, name, what)
    if not channel:
        return
    try:
        await slack.chat_postMessage(channel=channel, **message)
    except aiohttp.ClientConnectorError as err:
        # There was no connection, so Slack did not get the message.
        # Other network errors, such as a timeout, are raised: Slack can
        # have sent the message, and a second one would repeat it.
        raise _Retry(f'no connection for {what}') from err
    except errors.SlackApiError as err:
        response: typing.Any = err.response
        # HTTP 429 is a definite rejection that remains after the retry
        # of the client. Keep the entry: it is claimed again after
        # CLAIM_IDLE_MS, which is longer than a usual Retry-After.
        if getattr(response, 'status_code', 200) == 429:
            raise _Retry(f'Slack rate limit for {what}') from err
        if response.get('error') not in _NO_CHANNEL:
            raise
        LOGGER.warning(
            'Cannot post to Slack channel %r for %s: %s',
            name,
            what,
            response.get('error'),
        )


#: The most characters of a header block.
_HEADER_TEXT = 150


def swarm_run_blocks(entry: Entry) -> list[Entry]:
    """Return the blocks of a swarm run notice: the swarm, the run, its
    state, and the number of project runs in each state. The swarm name
    is text of a person, so it is plain text: it makes no links,
    formatting, or mentions. The other values are escaped."""
    state = entry['state']
    if entry.get('reason'):
        state = f'{state} ({entry["reason"]})'
    counts = (
        ', '.join(f'{n} {s}' for s, n in sorted(entry['counts'].items()))
        or 'no project runs'
    )
    url = links.swarm_run_url(entry['swarm_slug'], entry['run_id'])
    text = (
        f'Run {blocks.link(url, entry["run_id"])} {blocks.escape(state)}.\n'
        f'Project runs: {blocks.escape(counts)}. '
        f'Cost: ${blocks.escape(entry["cost"])}.'
    )
    return [
        {
            'type': 'header',
            'text': blocks.plain(entry['swarm_name'], _HEADER_TEXT),
        },
        blocks.section(text),
    ]


async def _post_to_code_channel(
    slack: SlackClient, runtime: forms.Runtime, entry: Entry
) -> bool:
    """Post the form to the Slack code channel of the ticket, when it has
    one; return ``False`` when it has none or the channel is gone, so
    that the form goes to the person."""
    channel = entry.get('code_channel_id')
    if not channel:
        return False
    try:
        if not await code_channels.is_code_channel(slack, channel):
            return False
    except (errors.SlackApiError, OSError, TimeoutError) as err:
        if handoffs.passing(err):
            raise _Retry(f'code channel lookup failed: {err}') from err
        if not (isinstance(err, errors.SlackApiError) and handoffs.gone(err)):
            raise
        code_channels.forget(channel)
        return False
    try:
        await _post_form(slack, runtime, entry, channel)
    except errors.SlackApiError as err:
        if not handoffs.gone(err):
            raise
        code_channels.forget(channel)
        LOGGER.info('The code channel of %s is gone', entry['short_id'])
        return False
    return True


async def close(slack: SlackClient, entry: Entry) -> None:
    """Replace each message of a resolved request with the decision.

    A message that fails for a temporary reason is kept, and
    :class:`_Retry` is raised after the other messages are updated.
    A message is dropped after ``_CLOSE_TRIES`` failures, or when Slack
    says that it cannot be updated. A Valkey failure also raises
    :class:`_Retry`, and no message is lost. When another consumer
    closes the same request, :class:`_Retry` is raised at once.

    """
    client: typing.Any = valkey.get_client()
    short_id = entry['short_id']
    lock = f'{_messages_key(entry["request_id"])}:closing'
    token = secrets.token_hex(16)
    try:
        # ponytail: a close that runs longer than the lock can overlap
        # with a second close.
        locked = await client.set(lock, token, nx=True, ex=_CLOSE_LOCK_TTL)
    except Exception as err:
        raise _Retry(f'cannot lock {short_id}') from err
    if not locked:
        raise _Retry(f'another consumer closes {short_id}')
    try:
        await _close(slack, client, entry)
    finally:
        try:
            await client.eval(_UNLOCK, 1, lock, token)
        except Exception:
            LOGGER.exception('Could not unlock %s', short_id)


async def _close(slack: SlackClient, client: typing.Any, entry: Entry) -> None:
    key = _messages_key(entry['request_id'])
    short_id = entry['short_id']
    try:
        # Before the read, so that a post that keeps its message after
        # the read closes it (see _remember()).
        await client.set(
            _resolved_key(entry['request_id']),
            orjson.dumps(entry),
            ex=_MESSAGES_TTL,
        )
        records = await client.lrange(key, 0, -1)
    except Exception as err:
        raise _Retry(f'cannot read the messages of {short_id}') from err
    if not records:
        # Usual for the bots of the other workspaces. A message that
        # _remember() keeps after the read sees the resolved entry.
        return
    kept: list[bytes] = []
    for raw in records:
        message = orjson.loads(raw)
        try:
            await slack.chat_update(
                channel=message['channel'],
                ts=message['ts'],
                blocks=_resolved_blocks(
                    entry,
                    message['summary'],
                    answer=message['channel'].startswith('D'),
                ),
                text=f'{entry["short_id"]} {entry["status"]}',
            )
        except Exception as err:
            LOGGER.exception(
                'Could not update %s in %s', message['ts'], message['channel']
            )
            response: typing.Any = getattr(err, 'response', None)
            gone = isinstance(err, errors.SlackApiError) and (
                response.get('error') in _GONE
            )
            tries = message.get('tries', 0) + 1
            if not gone and tries < _CLOSE_TRIES:
                kept.append(orjson.dumps(message | {'tries': tries}))
    # Append the kept messages, then trim the messages that were read
    # from the head. A failed append changes nothing, and a failed trim
    # only updates some messages again. A message that _remember()
    # appends during the updates stays, and is updated on the retry.
    try:
        if kept:
            await client.rpush(key, *kept)
            await client.expire(key, _MESSAGES_TTL)
        await client.ltrim(key, len(records), -1)
        left = await client.llen(key)
    except Exception as err:
        raise _Retry(f'cannot keep the messages of {short_id}') from err
    if left:
        raise _Retry(f'{left} message(s) of {short_id}')


async def answer(slack: SlackClient, submission: forms.Submission) -> bool:
    """Resolve the request of a ticket request form.

    Return ``False`` when the form is not for a ticket request. Raise
    :class:`slackwright.forms.Rejected` when Imbi does not accept the
    answer.

    """
    entry: Entry | None = submission.metadata.get(METADATA_KEY)
    if entry is None:
        return False
    await _resolve(slack, entry, submission)
    return True


def form_spec(entry: Entry) -> forms.FormSpec:
    """Return the form of a request, with the choices of the UI box.

    Raises :class:`pydantic.ValidationError` when slackwright refuses
    the form, for example when the question names a secret.

    """
    raw: list[object] = entry.get('options') or []
    options = [_label(o) for o in raw]
    fields: list[dict[str, typing.Any]]
    if entry['kind'] == 'approval':
        fields = [
            {
                'type': 'radio',
                'id': 'decision',
                'label': 'Decision',
                'options': [
                    ACCEPT if entry.get('proposal') else APPROVE,
                    REJECT,
                ],
            }
        ]
    elif options and _choosable(options):
        fields = [
            {
                'type': 'radio' if len(options) <= _MAX_RADIO else 'select',
                'id': 'choice',
                'label': 'Pick an answer',
                'options': options,
                'required': False,
            },
            {
                'type': 'text',
                'id': 'other',
                'label': 'Or write one',
                'multiline': True,
                'required': False,
            },
        ]
    else:
        fields = [
            {
                'type': 'text',
                'id': 'answer',
                'label': 'Your answer',
                'multiline': True,
            }
        ]
    return forms.FormSpec.model_validate(
        {
            'title': f'{entry["short_id"]} needs input'[:24],
            'intro': blocks.cut(_intro(entry, options), _MAX_INTRO),
            'fields': fields,
            'submit_label': 'Send',
            'mode': 'inline',
            'respondents': 'anyone',
        }
    )


def resolution(entry: Entry, values: dict[str, typing.Any]) -> Entry | None:
    """Return the resolve body for the answers; ``None`` when empty."""
    if entry['kind'] == 'approval':
        if values.get('decision') == ACCEPT:
            return {'status': 'accepted'}
        if values.get('decision') == APPROVE:
            return {
                'status': 'approved',
                'artifact_digests': entry.get('artifact_digests') or [],
            }
        return {'status': 'rejected'}
    text = (values.get('other') or values.get('answer') or '').strip()
    text = text or values.get('choice') or ''
    return {'status': 'answered', 'answer': text} if text else None


async def _resolve(
    slack: SlackClient, entry: Entry, submission: forms.Submission
) -> None:
    """Resolve the request as the user who answered."""
    body = resolution(entry, submission.values)
    if body is None:
        raise forms.Rejected('Pick an answer or write one.')
    try:
        user = await identity.resolve(slack, submission.user_id)
    except Exception:
        LOGGER.exception('Could not resolve Slack user %s', submission.user_id)
        raise forms.Rejected('Imbi is not available. Try again.') from None
    if user is None:
        raise forms.Rejected('There is no Imbi user with your Slack email.')
    path = (
        f'/organizations/{entry["org_slug"]}/tickets/{entry["short_id"]}'
        f'/requests/{entry["request_id"]}/resolve'
    )
    if entry.get('proposal'):
        verb = 'accept' if body['status'] == 'accepted' else 'reject'
        path = (
            f'/organizations/{entry["org_slug"]}/initiatives'
            f'/{entry["short_id"]}/proposals/{entry["request_id"]}/{verb}'
        )
        body = {}
    try:
        async with identity.api_client(user) as client:
            response = await client.post(path, json=body)
    except httpx.HTTPError:
        LOGGER.exception('Could not resolve %s', entry['request_id'])
        raise forms.Rejected('Imbi is not available. Try again.') from None
    _check(entry, response)


def _check(entry: Entry, response: httpx.Response) -> None:
    """Raise :class:`slackwright.forms.Rejected` for a refused answer.

    The form opens again when someone else can still answer it.

    """
    if response.is_success:
        return
    if entry.get('proposal') and response.status_code in (403, 404, 409):
        # The detail of these routes is a sentence.
        detail = identity.response_detail(response)
        raise forms.Rejected(
            f'{detail or "The proposal is gone"}.',
            retry=response.status_code == 403,
        )
    if response.status_code == 403:
        raise forms.Rejected('You do not have the ticket:resolve permission.')
    if response.status_code in (404, 409):
        detail = _detail(response)
        if detail.get('error') == 'request_resolved':
            message = f'{detail.get("resolved_by")} answered it first.'
        else:
            message = f'{detail.get("message") or "The request is gone"}.'
        raise forms.Rejected(message, retry=False)
    LOGGER.warning(
        'Resolve of %s failed: %s %s',
        entry['request_id'],
        response.status_code,
        response.text,
    )
    raise forms.Rejected('Imbi did not accept the answer.')


async def _post_form(
    slack: SlackClient, runtime: forms.Runtime, entry: Entry, channel: str
) -> None:
    if entry.get('proposal') and not _shows_all(entry):
        await _post_no_form(slack, entry, channel)
        return
    try:
        spec = form_spec(entry)
    except pydantic.ValidationError as err:
        LOGGER.info('No form for %s: %s', entry['request_id'], err)
        # Do not repeat the question: slackwright refused it, for
        # example because it asks for a secret.
        await _post_no_form(slack, entry, channel)
        return
    record = await runtime.post(
        slack,
        spec,
        channel_id=channel,
        thread_ts=None,
        requester='',
        metadata={METADATA_KEY: entry},
    )
    resolved = await _remember(entry, channel, record.message_ts)
    if resolved:
        # The request was resolved during the post, and close() can
        # have read the messages before this one was kept. Add the
        # resolved entry again, so that a consumer closes this message
        # with the retries of the stream.
        await _add_close(entry, resolved)


async def _post_no_form(
    slack: SlackClient, entry: Entry, channel: str
) -> None:
    what = 'proposal' if entry.get('proposal') else 'ticket'
    text = f'{_heading(entry)}\n\nThis {what} needs input. Answer it in Imbi.'
    await render.post_markdown(slack, channel, None, text)


async def _resolved(entry: Entry) -> bytes | None:
    """Return the JSON of the resolved entry when the request is
    resolved. Best effort: a Valkey failure returns ``None``."""
    try:
        client: typing.Any = valkey.get_client()
        resolved: bytes | None = await client.get(
            _resolved_key(entry['request_id'])
        )
    except Exception:
        LOGGER.exception('Could not read the state of %s', entry['short_id'])
        return None
    return resolved


async def _add_close(entry: Entry, resolved: bytes) -> None:
    """Add the resolved entry to the stream again.

    Raise :class:`_Retry` when that fails, so that the post entry is not
    acked. Its retry sees the resolved request and only adds the close.

    """
    try:
        client: typing.Any = valkey.get_client()
        await client.xadd(
            valkey.TICKET_REQUESTS_STREAM,
            {'request': resolved},
            maxlen=valkey.TICKET_REQUESTS_MAXLEN,
            approximate=True,
        )
    except Exception as err:
        raise _Retry(f'cannot close {entry["short_id"]}') from err


async def _remember(
    entry: Entry, channel: str, ts: str | None
) -> bytes | None:
    """Keep the id of a form message, to change it when the request is
    resolved. Best effort: when it fails, the form stays open.

    Return the JSON of the resolved entry when the request is already
    resolved.
    close() sets it before it reads the messages, so close() sees this
    message, or this function sees the resolved entry, or both.

    """
    summary = blocks.cut(
        render.neutralize_broadcasts(_question(entry, 'asked')), _MAX_INTRO
    )
    key = _messages_key(entry['request_id'])
    value = {'channel': channel, 'ts': ts, 'summary': summary}
    try:
        client: typing.Any = valkey.get_client()
        await client.rpush(key, orjson.dumps(value))
        await client.expire(key, _MESSAGES_TTL)
        resolved: bytes | None = await client.get(
            _resolved_key(entry['request_id'])
        )
    except Exception:
        LOGGER.exception('Could not keep the message of %s', entry['short_id'])
        return None
    return resolved


def _messages_key(request_id: str) -> str:
    # One key for each workspace: each bot closes the same request, and
    # a bot cannot update the messages of another workspace.
    team = identity.team_id()
    return f'{valkey.TICKET_REQUESTS_STREAM}:messages:{team}:{request_id}'


def _resolved_key(request_id: str) -> str:
    return f'{valkey.TICKET_REQUESTS_STREAM}:resolved:{request_id}'


def _resolved_blocks(
    entry: Entry, summary: str, *, answer: bool
) -> list[Entry]:
    """Return the blocks of a resolved request. The answer and the name
    are plain text, so they make no links, formatting, or mentions.

    ``answer`` adds the answer. Only a direct message shows it: an
    answer in the UI can be for the person on the ticket only.
    """
    status = entry['status']
    what = ' proposal' if entry.get('proposal') else ''
    header = blocks.plain(f'{entry["short_id"]}{what} {status}')
    resolved: list[Entry] = [
        {'type': 'header', 'text': header},
        {'type': 'markdown', 'text': summary},
    ]
    if answer and entry.get('answer'):
        text = blocks.plain(entry['answer'], blocks.SECTION_TEXT)
        resolved.append({'type': 'section', 'text': text})
    by = f'{status.capitalize()} by {entry["resolved_by"]}'
    resolved.append(
        {
            'type': 'context',
            'elements': [blocks.plain(by, blocks.CONTEXT_TEXT)],
        }
    )
    return resolved


async def _channel_id(slack: SlackClient, name: str) -> str | None:
    """Return the id of a channel by name (``#ops``, ``ops``) or id."""
    name = name.strip().lstrip('#')
    if _CHANNEL_ID.match(name):
        return name
    if name in _channels:
        return _channels[name]
    # Keep a miss for a time, so that an unknown name does not list all
    # channels again for each request.
    if _misses.get(name, 0.0) > time.monotonic():
        return None
    pages = await slack.conversations_list(
        types='public_channel,private_channel',
        exclude_archived=True,
        limit=_PAGE_SIZE,
    )
    async for page in pages:
        _channels.update({c['name']: c['id'] for c in page['channels']})
        if name in _channels:
            return _channels[name]
    _misses[name] = time.monotonic() + _MISS_TTL
    return None


async def _find_channel(
    slack: SlackClient, name: str | None, what: str
) -> str | None:
    """Return the id of the channel ``name`` for a post about ``what``.

    No message is posted yet, so a failure that can pass keeps the
    entry.
    """
    try:
        channel = await _channel_id(slack, name) if name else None
    except (errors.SlackApiError, OSError, TimeoutError) as err:
        if handoffs.passing(err):
            raise _Retry(f'channel lookup for {what} failed: {err}') from err
        raise
    if not channel:
        LOGGER.warning('No Slack channel %r for %s', name, what)
    return channel


async def _direct_channel(slack: SlackClient, email: str) -> str:
    """Return the direct message channel with the Slack user of ``email``."""
    user = await slack.users_lookupByEmail(email=email)
    opened = await slack.conversations_open(users=user['user']['id'])
    return str(opened['channel']['id'])


def _heading(entry: Entry) -> str:
    """Return a Markdown line that names and links the ticket, or the
    initiative of a proposal."""
    if entry.get('proposal'):
        key = entry['short_id']
        url = links.proposal_url(key, entry['request_id'])
        name = f'[{key}]({url})' if url else key
        title = render.neutralize_broadcasts(entry['ticket_title'])
        return f'**{name}** · {title}'
    return handoffs.heading(
        entry['short_id'], entry['ticket_title'], entry['org_slug']
    )


def _question(entry: Entry, verb: str) -> str:
    """Return the ticket heading and the question of the agent."""
    asker = entry.get('agent_name') or 'The agent'
    return f'{_heading(entry)}\n\n{asker} {verb}: **{entry["title"]}**'


def _intro(entry: Entry, options: list[str]) -> str:
    verb = 'asks for approval' if entry['kind'] == 'approval' else 'asks'
    parts = [_question(entry, verb)]
    if entry.get('why'):
        parts.append(entry['why'])
    if entry.get('artifacts'):
        parts.append(
            'Artifacts:\n'
            + '\n'.join(f'- `{_label(a)}`' for a in entry['artifacts'])
        )
    if options and not _choosable(options):
        parts.append('Options:\n' + '\n'.join(f'- {o}' for o in options))
    return render.neutralize_broadcasts('\n\n'.join(parts))


def _shows_all(entry: Entry) -> bool:
    """Return ``True`` when the form of a proposal has room for each
    action that Accept applies."""
    return len(_intro(entry, [])) <= _MAX_INTRO


def _choosable(options: list[str]) -> bool:
    """Return ``True`` when Slack can show ``options`` as choices."""
    return (
        len(options) <= _MAX_OPTIONS
        and len(set(options)) == len(options)
        and all(0 < len(o) <= _MAX_OPTION_LENGTH for o in options)
    )


def _label(value: object) -> str:
    """Return the text of an option or artifact, as the UI shows it."""
    return value if isinstance(value, str) else orjson.dumps(value).decode()


def _detail(response: httpx.Response) -> dict[str, typing.Any]:
    detail = identity.response_detail(response)
    if isinstance(detail, dict):
        return typing.cast('dict[str, typing.Any]', detail)
    return {}
