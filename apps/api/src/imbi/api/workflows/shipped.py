"""The pull requests and ticket keys that a deployment or a release
ships.

The ``deployment_recorded`` (:mod:`imbi.api.workflows.
deployment_trigger`) and ``release_recorded``
(:mod:`imbi.api.workflows.release_trigger`) triggers put them in the
payload of a run.
"""

import datetime
import logging
import re
import typing
from collections import abc

from psycopg import rows as pg_rows

from imbi.api.tickets import store as ticket_rows
from imbi.api.workflows import store
from imbi.common import clickhouse
from imbi.common import deployments as deployment_nodes
from imbi.common import graph as graph_db
from imbi.common.workflows.registry import deployment_recorded

LOGGER = logging.getLogger(__name__)

#: Text with the form of a ticket key, such as ``CSLEAD-12``, in a title
#: or a branch. Other trackers use the same form.
_TICKET_KEY = re.compile(
    r'(?<![A-Za-z0-9])([A-Za-z][A-Za-z0-9]{0,9})-(\d{1,18})(?![A-Za-z0-9])'
)


def ticket_keys(*texts: str | None) -> list[str]:
    """Return the sorted possible ticket keys in ``texts``, upper case.
    :func:`only_tickets` keeps the keys of tickets."""
    found = {
        f'{match.group(1).upper()}-{int(match.group(2))}'
        for text in texts
        if text
        for match in _TICKET_KEY.finditer(text)
    }
    return sorted(found, key=key_order)


async def only_tickets(
    pool: store.Pool, organization_id: str, keys: abc.Iterable[str]
) -> set[str]:
    """Return the ``keys`` that are tickets of the organization."""
    wanted = list(keys)
    if not wanted:
        return set()
    async with pool.connection() as conn:
        cursor = await conn.execute(
            'SELECT short_id FROM tickets.tickets'
            ' WHERE organization_id = %s AND short_id = ANY(%s)',
            (organization_id, wanted),
        )
        return {str(row[0]) for row in await cursor.fetchall()}


def key_order(key: str) -> tuple[str, int]:
    """The sort key of a ticket key: by prefix, then by number."""
    prefix, _, number = key.partition('-')
    return prefix, int(number)


def all_ticket_keys(
    pull_requests: abc.Iterable[dict[str, typing.Any]],
) -> list[str]:
    """Return the ticket keys of all ``pull_requests``, sorted."""
    return sorted(
        {key for pr in pull_requests for key in pr['ticket_keys']},
        key=key_order,
    )


def same_sha(left: str | None, right: str | None) -> bool:
    """Return whether two commits are the same, when one or both are
    the short form."""
    if not left or not right:
        return False
    left, right = left.lower(), right.lower()
    return left.startswith(right) or right.startswith(left)


def text(value: typing.Any) -> str | None:
    """Return a graph value as a string, ``None`` when empty."""
    parsed = graph_db.parse_agtype(value)
    return None if parsed is None or parsed == '' else str(parsed)


class PullRequests:
    """Reads the pull requests merged between two commits from
    ClickHouse, and the tickets that link them from Postgres."""

    def __init__(self, pool: store.Pool) -> None:
        self._pool = pool

    async def between(
        self,
        organization_id: str,
        project_id: str,
        previous: str | None,
        sha: str | None,
        until: datetime.datetime | None = None,
    ) -> list[dict[str, typing.Any]]:
        """Return the pull requests merged after ``previous`` up to
        ``sha``, oldest merge first, at most
        :data:`deployment_recorded.MAX_PULL_REQUESTS`.

        Imbi does not store commit ancestry, so the range is by time: a
        pull request whose merge commit is later than ``previous`` and
        not later than ``sha``. ``merged_at`` is only the fallback: GitHub
        sets it a second or two after the commit time.

        When ``sha`` is not synced yet, ``until`` ends the range instead.
        Empty when ``previous`` is unknown, the end is unknown, or it is
        before ``previous``.
        """
        if not previous or not sha or same_sha(previous, sha):
            return []
        try:
            rows = await self._merged_between(project_id, previous, sha, until)
        except Exception:  # ClickHouse down: the run starts without them
            LOGGER.exception(
                'Could not read the pull requests of project %s', project_id
            )
            return []
        linked = await self._linked_tickets(
            organization_id, [str(r['url']) for r in rows]
        )
        tickets = await only_tickets(
            self._pool,
            organization_id,
            ticket_keys(
                *(
                    t
                    for r in rows
                    for t in (str(r['title']), r.get('head_ref'))
                )
            ),
        )
        return [
            {
                'url': str(r['url']),
                'number': int(r['pr_number']),
                'title': str(r['title']),
                'branch': str(r.get('head_ref') or ''),
                'author': str(r['author']),
                'merged_by': str(r.get('merged_by') or ''),
                'ticket_keys': sorted(
                    tickets.intersection(
                        ticket_keys(str(r['title']), r.get('head_ref'))
                    )
                    | linked.get(ticket_rows.url_key(str(r['url'])), set()),
                    key=key_order,
                ),
            }
            for r in rows
        ]

    @staticmethod
    async def _merged_between(
        project_id: str,
        previous: str,
        sha: str,
        fallback: datetime.datetime | None,
    ) -> list[dict[str, typing.Any]]:
        commits = await clickhouse.query(
            'SELECT sha, coalesce(committed_at, authored_at) AS at'
            ' FROM commits FINAL'
            ' WHERE project_id = {project_id:String}'
            ' AND (startsWith(sha, {previous:String})'
            ' OR startsWith(sha, {sha:String}))',
            {
                'project_id': project_id,
                'previous': previous.lower(),
                'sha': sha.lower(),
            },
        )
        since = None
        until = fallback
        for commit in commits:
            at = deployment_nodes.as_utc(commit['at'])
            if same_sha(str(commit['sha']), previous):
                since = at
            if same_sha(str(commit['sha']), sha):
                until = at
        if since is None or until is None or until <= since:
            return []
        return await clickhouse.query(
            'SELECT pr_number, title, url, author, head_ref, merged_by,'
            # No match: the row has no merge commit, or it is not synced.
            " if(c.sha = '', merged_at, commit_at) AS at"
            ' FROM (SELECT * FROM pull_requests FINAL'
            ' WHERE project_id = {project_id:String} AND merged) AS pr'
            ' LEFT JOIN (SELECT sha,'
            ' coalesce(committed_at, authored_at) AS commit_at'
            ' FROM commits FINAL WHERE project_id = {project_id:String}) AS c'
            ' ON c.sha = pr.merge_commit_sha'
            " WHERE at > {since:DateTime64(3, 'UTC')}"
            " AND at <= {until:DateTime64(3, 'UTC')}"
            ' ORDER BY at, pr_number'
            ' LIMIT {limit:UInt32}',
            {
                'project_id': project_id,
                'since': since,
                'until': until,
                'limit': deployment_recorded.MAX_PULL_REQUESTS,
            },
        )

    async def _linked_tickets(
        self, organization_id: str, urls: list[str]
    ) -> dict[str, set[str]]:
        """Return the short ids of the tickets that link each pull
        request, and of their ancestors, by normalized URL. A child
        ticket opens a pull request for its parent, so the parent
        shipped it too."""
        if not urls:
            return {}
        async with (
            self._pool.connection() as conn,
            conn.cursor(row_factory=pg_rows.dict_row) as cursor,
        ):
            await cursor.execute(
                'WITH RECURSIVE up (url, organization_id, id) AS ('
                ' SELECT l.url, l.organization_id, l.ticket_id'
                ' FROM tickets.ticket_links AS l'
                " WHERE l.organization_id = %s AND l.kind = 'pull_request'"
                " AND rtrim(lower(l.url), '/') = ANY(%s)"
                ' UNION SELECT up.url, p.organization_id, p.id'
                ' FROM up JOIN tickets.tickets AS c'
                '   ON c.organization_id = up.organization_id'
                '  AND c.id = up.id'
                ' JOIN tickets.tickets AS p'
                '   ON p.organization_id = c.organization_id'
                '  AND p.id = c.parent_id)'
                ' SELECT up.url, t.short_id FROM up'
                ' JOIN tickets.tickets AS t'
                '   ON t.organization_id = up.organization_id'
                '  AND t.id = up.id',
                (organization_id, [ticket_rows.url_key(url) for url in urls]),
            )
            found: dict[str, set[str]] = {}
            for entry in await cursor.fetchall():
                found.setdefault(ticket_rows.url_key(entry['url']), set()).add(
                    str(entry['short_id']).upper()
                )
            return found
