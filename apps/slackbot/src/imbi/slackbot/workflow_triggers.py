"""Start the workflows whose Slack message trigger matches a message.

The bot keeps the ``slack_message`` trigger bindings of the workspace's
organization for :data:`RULES_TTL` and compares each channel message
with them, so imbi-api gets a call only for a message that matches.
imbi-api checks the binding again and refuses a run of a workflow that
is paused or changed.

These messages start no run:

- A message of this bot, so that a workflow that posts to the channel
  cannot start itself. Other bots can start a run.
- A direct message, also a group one.
- A message in a private channel that the trigger does not name, or that
  the person who activated the workflow is not a member of.
- An edit, a deletion, or a notice such as a join.
"""

import asyncio
import dataclasses
import http
import logging
import re
import time
import typing
from collections import abc

import httpx
import pydantic
from psycopg import rows
from slack_sdk import errors
from slackwright import inflight, ingest

from imbi.common import api
from imbi.common.workflows.registry import slack as slack_step
from imbi.common.workflows.registry import slack_message
from imbi.slackbot import identity, settings

LOGGER = logging.getLogger(__name__)

SlackClient = typing.Any

#: Seconds that the rules are kept. A new or changed trigger starts runs
#: after at most this time.
RULES_TTL = 30.0
#: Seconds before each new try to start a run that imbi-api did not take.
RETRY_DELAYS = (1.0, 5.0, 15.0)

#: The subtypes of a message that someone posted. The other subtypes are
#: edits, deletions, and channel notices.
_POSTED = frozenset(
    {None, 'bot_message', 'file_share', 'me_message', 'thread_broadcast'}
)

#: The id of a channel, a person, or a bot. It has a digit, so a name in
#: capital letters is not an id.
_SLACK_ID = re.compile(r'(?=[A-Z]*[0-9])[CGUWB][A-Z0-9]{8,}')

_RULES_QUERY = """
SELECT b.id::text AS binding, b.node_id, b.params, w.slug, w.activated_by
  FROM workflows.trigger_bindings AS b
  JOIN workflows.workflows AS w ON w.id = b.workflow_id
 WHERE b.organization_id = %s AND b.type = %s AND b.enabled
   AND NOT b.removed AND b.sync_state = 'synced' AND w.status = 'active'
"""


@dataclasses.dataclass(frozen=True)
class Rule:
    """One trigger of an active workflow."""

    binding: str
    node_id: str
    slug: str
    params: slack_message.Params
    #: The email of the person who activated the workflow.
    activated_by: str | None


_rules: list[Rule] = []
_expires_at = 0.0
#: What a failed call to Slack raises.
_SLACK_ERRORS = (errors.SlackApiError, OSError, TimeoutError)

#: What :func:`_lookup` found in Slack by key, and when to look again.
_found: dict[str, tuple[list[str], float]] = {}
_lock = asyncio.Lock()


def clear_cache() -> None:
    """Read the rules and the names again at the next message."""
    global _rules, _expires_at
    _rules = []
    _expires_at = 0.0
    _found.clear()


async def rules() -> list[Rule]:
    """Return the rules of the workspace's organization. When they
    cannot be read, return the last ones."""
    global _rules, _expires_at
    async with _lock:
        if time.monotonic() >= _expires_at:
            try:
                _rules = await _load()
            except Exception:
                LOGGER.exception('Could not read the Slack message triggers')
            _expires_at = time.monotonic() + RULES_TTL
        return _rules


async def _load() -> list[Rule]:
    db = identity.get_graph()
    org_id = await identity.workspace_org_id()
    if db is None or org_id is None:
        return []
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cur,
    ):
        await cur.execute(_RULES_QUERY, (org_id, slack_message.TYPE))
        found = await cur.fetchall()
    loaded: list[Rule] = []
    for row in found:
        try:
            params = slack_message.Params.model_validate(row['params'])
        except pydantic.ValidationError:
            LOGGER.warning(
                'Skipping the Slack message trigger %s of workflow %s: its '
                'parameters are not valid',
                row['node_id'],
                row['slug'],
            )
            continue
        loaded.append(
            Rule(
                row['binding'],
                row['node_id'],
                row['slug'],
                params,
                row['activated_by'],
            )
        )
    return loaded


def _matches_text(
    params: slack_message.Params, sender: str, in_thread: bool, text: str
) -> bool:
    """Whether the sender kind, the thread, and the text match. It calls
    nothing, so it is the first check."""
    folded = text.casefold()
    return (
        params.sender in ('anyone', sender)
        and params.thread
        in ('any', 'in_thread' if in_thread else 'standalone')
        and (
            not params.contains_text
            or any(v.casefold() in folded for v in params.contains_text)
        )
        and not any(v.casefold() in folded for v in params.not_contains_text)
        and (
            params.pattern is None
            or slack_message.compile_pattern(params.pattern).search(text)
            is not None
        )
    )


def _named(
    wanted: list[str],
    ids: abc.Iterable[str | None],
    names: list[str],
    email: str | None = None,
) -> bool:
    """Whether one value of ``wanted`` is the channel or the sender.

    A value that is an email address or an id matches only the email or
    the id, never a name: each person chooses their name in Slack, so a
    name can be the email address of another person.
    """
    folded = {name.casefold() for name in names}
    for value in wanted:
        if slack_step.EMAIL.fullmatch(value):
            if email and value.casefold() == email.casefold():
                return True
        elif _SLACK_ID.fullmatch(value):
            if value in ids:
                return True
        elif value.casefold() in folded:
            return True
    return False


async def _lookup(
    key: str, call: abc.Callable[[], abc.Awaitable[list[str | None]]]
) -> list[str]:
    """Return what ``call`` reads from Slack, without empty values: the
    names of a channel or a sender, the best first, or ids. They are kept
    for the identity cache TTL. A failed lookup gives none, and the next
    message tries again."""
    names, expires_at = _found.get(key, ([], 0.0))
    if time.monotonic() < expires_at:
        return names
    try:
        names = [name for name in await call() if name]
    except _SLACK_ERRORS:
        LOGGER.warning('Could not look up %s in Slack', key, exc_info=True)
        return []
    ttl = settings.get_slackbot_settings().identity_cache_ttl
    _found[key] = names, time.monotonic() + ttl
    return names


async def _channel_names(slack: SlackClient, channel: str) -> list[str]:
    async def call() -> list[str | None]:
        found = await slack.conversations_info(channel=channel)
        return [found['channel'].get('name')]

    return await _lookup(channel, call)


async def _is_member(
    slack: SlackClient, email: str | None, channel: str
) -> bool:
    """Whether the Slack user of ``email`` is a member of ``channel``.
    ``False`` when Slack does not tell."""
    if not email:
        return False

    async def user() -> list[str | None]:
        found = await slack.users_lookupByEmail(email=email)
        return [found['user']['id']]

    async def members() -> list[str | None]:
        pages = await slack.conversations_members(channel=channel, limit=1000)
        return [member async for page in pages for member in page['members']]

    ids = await _lookup(f'email:{email}', user)
    return bool(ids) and ids[0] in await _lookup(f'members:{channel}', members)


async def _sender_names(
    slack: SlackClient, event: dict[str, typing.Any]
) -> list[str]:
    """Return the display name, the full name, and the handle of a
    person, or the names of a bot."""

    async def person() -> list[str | None]:
        response = await slack.users_info(user=event['user'])
        found: dict[str, typing.Any] = response['user']
        return [
            found['profile'].get('display_name'),
            found.get('real_name'),
            found.get('name'),
        ]

    async def bot() -> list[str | None]:
        found = await slack.bots_info(bot=event['bot_id'])
        return [found['bot'].get('name')]

    names: list[str] = []
    # A bot can post each message with another name.
    if event.get('username'):
        names.append(event['username'])
    if event.get('bot_id'):
        names.extend(await _lookup(event['bot_id'], bot))
    elif event.get('user'):
        names.extend(await _lookup(event['user'], person))
    return names


async def dispatch(
    slack: SlackClient,
    event: dict[str, typing.Any],
    bot_user_id: str,
    bot_id: str,
) -> None:
    """Start a run of each workflow with a trigger that matches the
    message. A failure is only logged."""
    if (
        event.get('subtype') not in _POSTED
        or event.get('channel_type') not in ('channel', 'group')
        or event.get('user') == bot_user_id
        or event.get('bot_id') == bot_id
    ):
        return
    async with inflight.track():
        try:
            await _dispatch(slack, event)
        except Exception:
            LOGGER.exception(
                'Could not match %s/%s with the workflow triggers',
                event['channel'],
                event['ts'],
            )


async def _dispatch(slack: SlackClient, event: dict[str, typing.Any]) -> None:
    current = await rules()
    if not current:
        return
    text = ingest.message_text(event)
    sender = 'bot' if event.get('bot_id') else 'person'
    thread_ts = event.get('thread_ts') or event['ts']
    in_thread = thread_ts != event['ts']
    # The free checks first: each lookup can call Slack.
    found = [
        r for r in current if _matches_text(r.params, sender, in_thread, text)
    ]
    if not found:
        return
    channel = event['channel']
    channel_names = await _channel_names(slack, channel)
    found = [
        r
        for r in found
        if _named(r.params.channels, [channel], channel_names)
        or (not r.params.channels and event['channel_type'] == 'channel')
    ]
    private = event['channel_type'] != 'channel'
    if private:
        # The run shows the message to the person who activated the
        # workflow, so they must be able to read it in Slack.
        found = [
            r
            for r in found
            if await _is_member(slack, r.activated_by, channel)
        ]
    if not found:
        return
    sender_names, email = await asyncio.gather(
        _sender_names(slack, event), _email(slack, event)
    )
    ids = [event.get('user'), event.get('bot_id')]
    found = [
        r
        for r in found
        if not r.params.users
        or _named(r.params.users, ids, sender_names, email)
    ]
    org_slug = await identity.workspace_org_slug()
    if not found or org_slug is None:
        return
    payload = {
        'message': event,
        'text': text,
        'channel': channel,
        'channel_name': next(iter(channel_names), None),
        'sender': sender,
        'user': event.get('user'),
        'user_name': next(iter(sender_names), None),
        'user_email': email,
        'ts': event['ts'],
        'thread_ts': thread_ts,
        'in_thread': in_thread,
    }
    config = settings.get_slackbot_settings()
    async with api.Imbi(
        base_url=config.api_base_url, token=config.api_token, timeout=10
    ) as client:
        await asyncio.gather(
            *(
                _start(client, org_slug, rule, payload, private)
                for rule in found
            )
        )


async def _email(
    slack: SlackClient, event: dict[str, typing.Any]
) -> str | None:
    """Return the email of the sender when they are an Imbi user."""
    if not event.get('user') or event.get('bot_id'):
        return None
    try:
        user = await identity.resolve(slack, event['user'])
    except _SLACK_ERRORS:
        LOGGER.warning('Could not look up %s', event['user'], exc_info=True)
        return None
    return user.email if user else None


async def _start(
    client: httpx.AsyncClient,
    org_slug: str,
    rule: Rule,
    payload: dict[str, typing.Any],
    private: bool,
) -> None:
    """Start the run of ``rule``. The idempotency key is the message and
    the trigger, so a repeat starts no second run.

    For a private channel, imbi-api refuses the run when the activator is
    no longer the person whose membership was checked."""
    message = f'{payload["channel"]}:{payload["ts"]}'
    error = ''
    for delay in (0.0, *RETRY_DELAYS):
        await asyncio.sleep(delay)
        try:
            response = await client.post(
                f'/organizations/{org_slug}/workflows/{rule.slug}/runs',
                json={
                    'trigger': rule.node_id,
                    'binding': rule.binding,
                    'payload': payload,
                    'activated_by': rule.activated_by if private else None,
                },
                headers={
                    'X-Imbi-Slack-Message': message,
                    'Idempotency-Key': f'{message}:{rule.binding}',
                },
            )
        except httpx.HTTPError as err:
            error = repr(err)
            continue
        if response.is_success:
            return
        error = f'{response.status_code} {response.text}'
        if response.status_code == http.HTTPStatus.CONFLICT:
            # Paused or changed since the rules were read.
            LOGGER.info('No run of %s for %s: %s', rule.slug, message, error)
            return
        if not (
            response.is_server_error
            or response.status_code == http.HTTPStatus.TOO_MANY_REQUESTS
        ):
            break
    LOGGER.error(
        'Could not start workflow %s for %s: %s', rule.slug, message, error
    )
