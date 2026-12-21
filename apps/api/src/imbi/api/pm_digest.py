"""The status digest of the PM agent (PRD I4).

After the daily pass of the PM agent of an organization, Imbi posts a
digest of each active initiative that has a Slack channel. Imbi builds
the digest from its own data, so it costs no model call. imbi-slackbot
posts it (:mod:`imbi.common.slack_messages`).
"""

import asyncio
import decimal
import logging
import typing
import uuid

import fastapi

from imbi.api import slackbot, teams
from imbi.api.tickets import numbers, order
from imbi.common import graph, slack_markdown, slack_messages

if typing.TYPE_CHECKING:
    from imbi.api.endpoints.initiatives import Initiative

LOGGER = logging.getLogger(__name__)

type Row = dict[str, typing.Any]

#: The days of the shares in the digest.
DAYS = 7

#: The most blocked tickets of an initiative in the digest.
BLOCKED_LIMIT = 10

# The person who must act: the assignee of a person ticket, else the
# owner.
_BLOCKED: typing.LiteralString = (
    'SELECT initiative_id, short_id, title, status, whom FROM ('
    'SELECT initiative_id, short_id, title, status,'
    " CASE WHEN assignee_kind = 'person' AND assignee IS NOT NULL"
    ' THEN assignee ELSE owner END AS whom, row_number() OVER'
    ' (PARTITION BY initiative_id ORDER BY updated_at) AS n'
    ' FROM tickets.tickets WHERE organization_id = %s'
    " AND initiative_id = ANY(%s) AND status IN ('blocked', 'needs_review')"
    ') AS b WHERE n <= %s ORDER BY n'
)

_e = slack_markdown.escape


class OrgData(typing.NamedTuple):
    """What the digests of an organization read one time."""

    #: :func:`numbers.starts_by_initiative`.
    starts: dict[uuid.UUID, dict[str, list[Row]]]
    backlog: order.Backlog
    #: :func:`teams.by_id` of the teams of the pools.
    teams: dict[str, dict[str, str]]
    #: The blocked tickets of each initiative.
    blocked: dict[uuid.UUID, list[Row]]


def _percent(value: float | None) -> str:
    return '-' if value is None else f'{value:.0%}'


def _usd(value: decimal.Decimal) -> str:
    return f'${value:,.2f}'


def build(initiative: Initiative, data: OrgData) -> str:
    """Return the digest of the initiative, as Slack Markdown."""
    pools = numbers.shares(
        data.starts[initiative.id],
        data.backlog,
        order.lane_key(initiative.id),
    )
    blocked = data.blocked.get(initiative.id, [])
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
        team = data.teams.get(order.team_of(pool['pool']) or '')
        name = _e(team['name']) if team else 'Agents'
        lines.append(
            f'- {name}: {_percent(pool["actual_share"])}, due '
            f'{_percent(pool["due_share"])}'
        )
    if not pools:
        lines.append('- No starts and no ready tickets.')
    lines.append('Blocked:' if blocked else 'Blocked: nothing.')
    lines.extend(
        f'- {_e(row["short_id"])} {_e(row["title"])}: '
        f'{row["status"].replace("_", " ")}, on {_e(str(row["whom"]))}'
        for row in blocked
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


async def _org_data(
    db: graph.Graph, org_id: str, initiatives: list[Initiative]
) -> OrgData:
    async with db.pool.connection() as conn:
        starts = await numbers.starts_by_initiative(
            conn, org_id, DAYS, [i.id for i in initiatives]
        )
        backlog = await order.Backlog.read(conn, org_id)
        cursor = await conn.execute(
            _BLOCKED, (org_id, [i.id for i in initiatives], BLOCKED_LIMIT)
        )
        found = await cursor.fetchall()
    blocked: dict[uuid.UUID, list[Row]] = {}
    for initiative_id, short_id, title, status, whom in found:
        blocked.setdefault(initiative_id, []).append(
            {
                'short_id': short_id,
                'title': title,
                'status': status,
                'whom': whom,
            }
        )
    pools = {*backlog.pools, *(p for s in starts.values() for p in s)}
    names = await teams.by_id(
        db, org_id, sorted(t for p in pools if (t := order.team_of(p)))
    )
    return OrgData(starts, backlog, names, blocked)


async def send(
    db: graph.Graph,
    org_id: str,
    slackbot_url: str,
    initiatives: list[Initiative],
) -> None:
    """Post the digest of each initiative in ``initiatives`` to its
    Slack channel. A failed post is logged and skipped.

    ponytail: no retry; the next daily pass sends the next digest.
    """
    if not initiatives:
        return
    data = await _org_data(db, org_id, initiatives)
    await asyncio.gather(
        *(_post(slackbot_url, i, build(i, data)) for i in initiatives)
    )


async def _post(slackbot_url: str, initiative: Initiative, text: str) -> None:
    post = slack_messages.PostRequest(
        channel=initiative.slack_channel or '', text=text
    )
    try:
        found = await slackbot.call(
            slackbot_url, slack_messages.POST_PATH, post, posts=True
        )
        error = slack_messages.Result.model_validate(found).error
    except fastapi.HTTPException as e:
        error = str(e.detail)
    if error:
        LOGGER.warning(
            'The digest of initiative %s was not posted: %s',
            initiative.key,
            error,
        )
