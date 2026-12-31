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
from imbi.common import graph, valkey

type Row = dict[str, typing.Any]

_MAX_TITLE = 300
#: The most characters of one text of an action.
_MAX_TEXT = 500
#: The most actions that the message lists.
_MAX_ACTIONS = 10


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
        f'Not applied: {_what(item["action"])}. {item["reason"]}'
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
    actions = [
        item['action'] for item in row['actions'] if item['state'] == 'pending'
    ]
    lines = [f'- {_line(action)}' for action in actions[:_MAX_ACTIONS]]
    if len(actions) > _MAX_ACTIONS:
        lines.append(f'- and {len(actions) - _MAX_ACTIONS} more')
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
        'title': _cut(row['summary'], _MAX_TITLE) or 'Proposal',
        'why': '\n'.join(lines),
        'options': None,
        'artifacts': None,
        'artifact_digests': None,
    }


def _what(action: Row) -> str:
    """What an action does, and to what."""
    what = str(action.get('action', '')).replace('_', ' ').capitalize()
    subject = (
        action.get('ticket') or action.get('title') or action.get('other')
    )
    if subject:
        what += f' {_cut(subject, _MAX_TITLE)}'
    if action.get('stage'):
        what += f' from {action.get("from_stage")} to {action["stage"]}'
    return what


def _line(action: Row) -> str:
    """One line for an action: what it does, and why."""
    texts = (
        _cut(action.get(field), _MAX_TEXT)
        for field in ('question', 'answer', 'reason')
    )
    return ': '.join([f'**{_what(action)}**', *filter(None, texts)])


def _cut(value: object, limit: int) -> str:
    """``value`` as one line of at most ``limit`` characters."""
    text = ' '.join(str(value or '').split())
    return text if len(text) <= limit else f'{text[: limit - 1]}…'
