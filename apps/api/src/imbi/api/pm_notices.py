"""Tell a person that a proposal of the PM agent waits for them.

Each entry goes to :data:`imbi.common.valkey.TICKET_REQUESTS_STREAM`,
with ``proposal`` set. The slackbot sends it as a direct message with a
form to :func:`decider`, or posts it to the Slack channel of the
initiative when the direct message fails. An entry with ``resolved``
set replaces the form with the decision.

Best effort: a proposal that is not announced is still in the To do list
of the person and on the page of the initiative.
"""

import typing
from collections import abc

from imbi.api import pm_proposals
from imbi.api.tickets import announce
from imbi.common import graph, slack_markdown, valkey

type Row = dict[str, typing.Any]

_MAX_TITLE = 300


def decider(initiative: Row) -> str:
    """The person to ask for a decision: the person in the role that
    approves, else the product owner, else who made the initiative."""
    roles: dict[str, str] = initiative['roles']
    role = initiative['approval'].get('role')
    return (
        (roles.get(role) if role else None)
        or roles.get(pm_proposals.OWNER_ROLE)
        or initiative['created_by']
    )


async def waiting(db: graph.Graph, org_slug: str, proposal: Row) -> None:
    """Announce ``proposal``, which waits for a decision."""
    found = await pm_proposals.pending(
        db, proposal['organization_id'], proposal['id']
    )
    for row in found:
        await _publish(_entry(org_slug, row))


async def decided(
    key: str, proposal: Row, accepted: abc.Iterable[int] = ()
) -> None:
    """Announce the decision of a person on ``proposal``. ``accepted``
    are the indexes of the actions that they accepted: the message says
    which of these Imbi did not apply, and why."""
    missed = [
        f'Not applied: {_what(item["action"], lambda v: _cut(v, _MAX_TITLE))}.'
        f' {item["reason"]}'
        for item in (proposal['actions'][at] for at in accepted)
        if item['state'] in ('refused', 'failed')
    ]
    await _publish(
        {
            'resolved': True,
            'proposal': True,
            'short_id': key,
            'request_id': str(proposal['id']),
            'status': 'rejected'
            if proposal['status'] == 'rejected'
            else 'accepted',
            'answer': '\n'.join(missed) or None,
            'resolved_by': proposal['decided_by'],
        }
    )


async def _publish(value: Row) -> None:
    try:
        client = valkey.get_client()
    except RuntimeError:
        return
    await announce.publish(client, value)


def _entry(org_slug: str, row: Row) -> Row:
    initiative: Row = row['initiative']
    # Each action is complete: the slackbot offers Accept only when its
    # message has room for all of them. ``#n`` is the number that a
    # prerequisite of an action uses.
    lines = [
        _lines(number, item['action'])
        for number, item in enumerate(row['actions'], 1)
        if item['state'] == 'pending'
    ]
    return {
        'proposal': True,
        'org_slug': org_slug,
        # The key takes the place of the ticket.
        'short_id': initiative['key'],
        'ticket_title': initiative['name'],
        'agent_name': 'The PM agent',
        'slack_channel': initiative['slack_channel'],
        'recipient': decider(initiative),
        'request_id': str(row['id']),
        'kind': 'approval',
        'title': slack_markdown.escape(
            _cut(row['summary'], _MAX_TITLE) or 'Proposal'
        ),
        'why': '\n'.join(lines),
        'options': None,
        'artifacts': None,
        'artifact_digests': None,
    }


def _subject(action: Row) -> str | None:
    """The field that names what an action is about."""
    return next(
        (k for k in ('ticket', 'title', 'other') if action.get(k)), None
    )


def _what(action: Row, show: abc.Callable[[str], str] = str) -> str:
    """What an action does, and to what. ``show`` formats each value."""
    what = str(action.get('action', '')).replace('_', ' ').capitalize()
    if key := _subject(action):
        what += f' {show(_text(action[key]))}'
    if action.get('stage'):
        what += (
            f' from {show(_text(action.get("from_stage")))}'
            f' to {show(_text(action["stage"]))}'
        )
    return what


def _lines(number: int, action: Row) -> str:
    """One action: what it does and why, then each other field that it
    sets, one to a line. Each value shows as plain text, so Markdown in
    it cannot hide a part of it."""
    escape = slack_markdown.escape
    # The fields that the first line shows.
    shown = {'action', 'reason', _subject(action)}
    if action.get('stage'):
        shown |= {'stage', 'from_stage'}
    fields = dict(action)
    if action.get('action') == 'rank_ticket' and not action.get('after'):
        fields['after'] = 'first'
    head = [
        f'- #{number} **{_what(action, escape)}**',
        escape(_text(action.get('reason'))),
    ]
    return '\n'.join(
        [': '.join(filter(None, head))]
        + [
            f'  - {name.replace("_", " ")}: {escape(_text(value))}'
            for name, value in fields.items()
            if name not in shown
            and value is not False
            and value not in (None, '', [])
        ]
    )


def _text(value: object) -> str:
    """``value`` as one line."""
    if isinstance(value, list):
        value = ', '.join(map(str, typing.cast('list[object]', value)))
    return ' '.join(str('' if value is None else value).split())


def _cut(value: object, limit: int) -> str:
    """``value`` as one line of at most ``limit`` characters."""
    text = _text(value or '')
    return text if len(text) <= limit else f'{text[: limit - 1]}…'
