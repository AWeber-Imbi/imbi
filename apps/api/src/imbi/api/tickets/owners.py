"""The owner of a ticket: a person, or the service account of an agent.

A person is an email. The service account of an agent owns a ticket that
a workflow made when no person started or caused the run; it is a slug.
No person has such a ticket, so what waits on its owner goes to the Slack
channel of a team (:func:`route`).
"""

import typing

from imbi.common import graph

type Row = dict[str, typing.Any]

#: The agent of a ticket, its team, and the team of the ticket's first
#: project. A team with no channel, or an empty channel, uses its slug.
_ROUTE: typing.LiteralString = """
OPTIONAL MATCH (a)-[:OWNED_BY]->(t:Team)
OPTIONAL MATCH (:Project {{id: {project_id}}})-[:OWNED_BY]->(p:Team)
RETURN a.name AS name, a.settings AS settings,
       a.slack_channel AS slack_channel,
       CASE WHEN coalesce(t.slack_channel, '') = '' THEN t.slug
            ELSE t.slack_channel END AS agent_team_channel,
       CASE WHEN coalesce(p.slack_channel, '') = '' THEN p.slug
            ELSE p.slack_channel END AS project_team_channel
"""
_AGENT_ROUTE: typing.LiteralString = 'MATCH (a:Agent {{id: {agent}}})' + _ROUTE
_ACCOUNT_ROUTE: typing.LiteralString = (
    'MATCH (a:Agent)-[:ACTS_AS]->(:ServiceAccount {{slug: {agent}}})' + _ROUTE
)
_COLUMNS = [
    'name',
    'settings',
    'slack_channel',
    'agent_team_channel',
    'project_team_channel',
]


def is_person(owner: str | None) -> bool:
    """Whether the owner of a ticket is a person. A person is an email;
    the slug of a service account has no ``@``."""
    return '@' in (owner or '')


def owner_person(task: Row) -> str | None:
    """Return the owner of ``task`` when they are a person."""
    return str(task['owner']) if is_person(task['owner']) else None


async def route(
    db: graph.Graph, task: Row, agent_id: str | None
) -> tuple[Row, str | None]:
    """Return the ``name`` and ``settings`` of an agent, and the Slack
    channel for what waits on a person in ``task``.

    The agent is ``agent_id``, else the one whose service account owns
    the ticket. The channel is the team channel of the first project of
    the ticket, else the agent's channel, else the agent team's channel.
    """
    projects: list[Row] = task.get('projects') or []
    records = await db.execute(
        _AGENT_ROUTE if agent_id else _ACCOUNT_ROUTE,
        {
            'agent': agent_id or task['owner'],
            'project_id': projects[0]['project_id'] if projects else None,
        },
        _COLUMNS,
    )
    row: Row = (
        {k: graph.parse_agtype(v) for k, v in records[0].items()}
        if records
        else {}
    )
    return row, (
        row.get('project_team_channel')
        or row.get('slack_channel')
        or row.get('agent_team_channel')
    )
