"""The status digest of the PM agent (PRD I4).

After the daily pass of the PM agent of an organization, Imbi posts a
digest of each active initiative that has a Slack channel. Imbi builds
the digest from its own data, so it costs no model call. imbi-slackbot
posts it (:mod:`imbi.common.slack_messages`).
"""

import decimal
import logging
import typing

import httpx

from imbi.api import teams
from imbi.api.tickets import numbers, order
from imbi.common import graph, slack_messages
from imbi.common.auth import core

if typing.TYPE_CHECKING:
    from imbi.api.endpoints.initiatives import Initiative

LOGGER = logging.getLogger(__name__)

type Row = dict[str, typing.Any]

#: The days of the shares in the digest.
DAYS = 7

#: The most blocked tickets in the digest.
BLOCKED_LIMIT = 10

#: Seconds that the post to imbi-slackbot may take.
_POST_TIMEOUT = 40

# The person who must act: the assignee of a person ticket, else the
# owner.
_BLOCKED: typing.LiteralString = (
    'SELECT short_id, title, status,'
    " CASE WHEN assignee_kind = 'person' AND assignee IS NOT NULL"
    ' THEN assignee ELSE owner END AS whom'
    ' FROM tickets.tickets WHERE organization_id = %s'
    " AND initiative_id = %s AND status IN ('blocked', 'needs_review')"
    ' ORDER BY updated_at LIMIT %s'
)

_e = slack_messages.escape_markdown


def _percent(value: float | None) -> str:
    return '-' if value is None else f'{value:.0%}'


def _usd(value: decimal.Decimal) -> str:
    return f'${value:,.2f}'


async def build(db: graph.Graph, org_id: str, initiative: Initiative) -> str:
    """Return the digest of the initiative, as Slack Markdown."""
    async with db.pool.connection() as conn:
        by_day = await numbers.starts_by_day(conn, org_id, initiative.id, DAYS)
        backlog = await order.Backlog.read(conn, org_id)
        cursor = await conn.execute(
            _BLOCKED, (org_id, initiative.id, BLOCKED_LIMIT)
        )
        blocked = await cursor.fetchall()
    pools = numbers.shares(by_day, backlog, order.lane_key(initiative.id))
    names = await teams.by_id(
        db, org_id, [t for p in pools if (t := order.team_of(p['pool']))]
    )
    closed = initiative.tickets - initiative.open_tickets
    target = (
        f'Target date: {initiative.target_date}.'
        if initiative.target_date
        else 'A stream: no target date.'
    )
    lines = [
        f'*Status of {_e(initiative.key)}: {_e(initiative.name)}*',
        f'Progress: {closed} of {initiative.tickets} tickets are closed. '
        + target,
        f'Share of the starts in {DAYS} days, against the due share:',
    ]
    for pool in pools:
        team = names.get(order.team_of(pool['pool']) or '')
        name = _e(team['name']) if team else 'Agents'
        lines.append(
            f'- {name}: {_percent(pool["actual_share"])}, due '
            f'{_percent(pool["due_share"])}'
        )
    if not pools:
        lines.append('- No starts and no ready tickets.')
    lines.append('Blocked:' if blocked else 'Blocked: nothing.')
    lines.extend(
        f'- {_e(short_id)} {_e(title)}: {status.replace("_", " ")}, '
        f'on {_e(str(whom))}'
        for short_id, title, status, whom in blocked
    )
    flags = [
        name
        for name, on in (
            ('At risk', initiative.health == 'at_risk'),
            ('Spending cap reached', initiative.cap_reached),
        )
        if on
    ]
    lines.append(f'Flags: {", ".join(flags) or "none"}.')
    cap = (
        f' The cap is {_usd(initiative.spending_cap)}.'
        if initiative.spending_cap is not None
        else ''
    )
    lines.append(
        f'Agent cost: {_usd(initiative.cost_total + initiative.pm_cost)},'
        f' of which the PM agent is {_usd(initiative.pm_cost)}.' + cap
    )
    return '\n'.join(lines)


async def send(
    db: graph.Graph,
    org_id: str,
    initiatives: list[Initiative],
    slackbot_url: str,
) -> None:
    """Post the digest of each active initiative with a Slack channel.
    A failed post is logged and skipped.

    ponytail: no retry; the next daily pass sends the next digest.
    """
    if not slackbot_url:
        return
    for initiative in initiatives:
        if initiative.status != 'active' or not initiative.slack_channel:
            continue
        error = await _post(
            slackbot_url,
            slack_messages.PostRequest(
                channel=initiative.slack_channel,
                text=await build(db, org_id, initiative),
            ),
        )
        if error:
            LOGGER.warning(
                'The digest of initiative %s was not posted: %s',
                initiative.key,
                error,
            )


async def _post(
    slackbot_url: str, post: slack_messages.PostRequest
) -> str | None:
    """Post through imbi-slackbot. Return why it failed, or None."""
    try:
        async with httpx.AsyncClient(timeout=_POST_TIMEOUT) as client:
            response = await client.post(
                f'{slackbot_url}{slack_messages.POST_PATH}',
                json=post.model_dump(),
                headers={
                    'Authorization': f'Bearer {core.create_slackbot_token()}'
                },
            )
        response.raise_for_status()
        return slack_messages.Result.model_validate(response.json()).error
    except (httpx.HTTPError, ValueError) as e:
        return str(e) or type(e).__name__
