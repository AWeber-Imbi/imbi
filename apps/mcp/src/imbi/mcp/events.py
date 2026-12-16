"""MCP events: ticket and operations log changes that a client can
subscribe to, with the MCP Events extension (SEP-3415).

Each event type reads a feed endpoint of imbi-api from the client's
cursor, so this server keeps no state. The read sends the caller's
credentials, so imbi-api checks the caller's access on each read, and a
subscription ends when the API refuses it.

The feeds say what changed and where, with no text that a person wrote:
a client can act on an event while nobody watches, and that text could
tell it what to do. The client reads the rest with the Imbi tools.
"""

from __future__ import annotations

import datetime
import http
import typing

import fastmcp_events
import pydantic

from mcp.shared.exceptions import MCPError
from mcp.types import INVALID_PARAMS

if typing.TYPE_CHECKING:
    import httpx2

#: The error codes of SEP-3415. Either one ends a subscription.
_NOT_FOUND = -32023
_FORBIDDEN = -32024

#: The time between two reads for one subscription.
POLL_INTERVAL_MS = 15_000

#: The most events of one read.
MAX_EVENTS = 100

#: API answers that end a subscription. An expired token is one of them:
#: a push stream keeps the token it started with, so it cannot recover.
_REFUSALS: dict[int, int] = {
    http.HTTPStatus.BAD_REQUEST: INVALID_PARAMS,
    http.HTTPStatus.UNAUTHORIZED: _FORBIDDEN,
    http.HTTPStatus.FORBIDDEN: _FORBIDDEN,
    http.HTTPStatus.NOT_FOUND: _NOT_FOUND,
    http.HTTPStatus.UNPROCESSABLE_ENTITY: INVALID_PARAMS,
}

type Body = dict[str, typing.Any]

Organization = typing.Annotated[
    str,
    # The slug goes into the path of the API request.
    pydantic.Field(
        pattern=r'^[A-Za-z0-9_-]+$', description='The organization slug'
    ),
]


class TicketEvent(pydantic.BaseModel):
    """A ticket changed: it was created, its status changed, a person or
    an agent was assigned, a person commented (`turn`), and so on. Read
    the ticket to get the details."""

    ticket: str = pydantic.Field(description='The short id, such as T-12')
    type: str = pydantic.Field(
        description='What changed, such as `state.changed`'
    )
    status: str | None = pydantic.Field(
        default=None, description='The new status, for `state.changed`'
    )
    actor_kind: str
    actor_id: str | None = None

    def for_subscription(
        self,
        organization: Organization,
        ticket: typing.Annotated[
            str | None,
            pydantic.Field(description='Only this ticket, such as T-12'),
        ] = None,
        types: typing.Annotated[
            list[str] | None,
            pydantic.Field(
                description='Only these types, such as `state.changed`, '
                '`ticket.created`, or `turn` (a comment)'
            ),
        ] = None,
    ) -> TicketEvent:
        # The API does the filtering.
        del organization, ticket, types
        return self


class OperationEvent(pydantic.BaseModel):
    """An operations log entry was added or changed, such as a deployment
    that started or completed."""

    entry_id: str
    entry_type: str = pydantic.Field(description='Such as `Deployed`')
    project_id: str
    project_slug: str
    environment_slug: str
    version: str | None = None
    status: str | None = pydantic.Field(
        default=None, description='The deployment status, when there is one'
    )
    completed_at: datetime.datetime | None = None

    def for_subscription(
        self,
        organization: Organization,
        project: typing.Annotated[
            str | None, pydantic.Field(description='Only this project slug')
        ] = None,
        environment: typing.Annotated[
            str | None,
            pydantic.Field(description='Only this environment slug'),
        ] = None,
        entry_type: typing.Annotated[
            str | None,
            pydantic.Field(
                description='Only this type, such as `Deployed` or '
                '`Rolled Back`'
            ),
        ] = None,
    ) -> OperationEvent:
        # The API does the filtering.
        del organization, project, environment, entry_type
        return self


def _ticket_event(row: Body) -> fastmcp_events.Event:
    return fastmcp_events.Event(
        event_id=row['event_id'],
        timestamp=datetime.datetime.fromisoformat(row['at']),
        data={
            'ticket': row['short_id'],
            'type': row['type'],
            'status': row['status'],
            'actor_kind': row['actor_kind'],
            'actor_id': row['actor_id'],
        },
    )


def _operation_event(row: Body) -> fastmcp_events.Event:
    return fastmcp_events.Event(
        event_id=f'{row["id"]}:{row["revision"]}',
        timestamp=datetime.datetime.fromtimestamp(
            row['revision'] / 1_000_000, datetime.UTC
        ),
        data={**row, 'entry_id': row['id']},
    )


def extension(
    client: httpx2.AsyncClient, prefix: str
) -> fastmcp_events.EventsExtension:
    """Build the extension that serves the events.

    Args:
        client: The Imbi API client, which sends the caller's
            Authorization header.
        prefix: The mount prefix of the API routes.

    """
    events = fastmcp_events.EventsExtension(poll_interval_ms=POLL_INTERVAL_MS)
    events.event('ticket.changed')(TicketEvent)
    events.event('operation.logged')(OperationEvent)

    async def read(
        poll: fastmcp_events.EventPoll,
        feed: str,
        filters: Body,
        convert: typing.Callable[[Body], fastmcp_events.Event],
    ) -> fastmcp_events.EventBatch:
        params: Body = {
            'after': poll.cursor,
            'limit': min(poll.max_events or MAX_EVENTS, MAX_EVENTS),
            **filters,
        }
        if poll.max_age_ms is not None:
            oldest = datetime.datetime.now(datetime.UTC) - datetime.timedelta(
                milliseconds=poll.max_age_ms
            )
            params['since'] = oldest.isoformat()
        response = await client.get(
            f'{prefix}/organizations/{poll.arguments["organization"]}/{feed}',
            params={k: v for k, v in params.items() if v is not None},
        )
        code = _REFUSALS.get(response.status_code)
        if code is not None:
            raise MCPError(
                code, f'Imbi refused the read: {response.status_code}'
            )
        response.raise_for_status()
        page = response.json()
        return fastmcp_events.EventBatch(
            events=[convert(row) for row in page['data']],
            cursor=page['cursor'],
            has_more=page['has_more'],
            truncated=page['truncated'],
        )

    @events.reader(TicketEvent)
    async def read_tickets(
        poll: fastmcp_events.EventPoll,
    ) -> fastmcp_events.EventBatch:
        filters = {
            'ticket': poll.arguments['ticket'],
            'type': poll.arguments['types'],
        }
        return await read(poll, 'tickets/feed', filters, _ticket_event)

    @events.reader(OperationEvent)
    async def read_operations(
        poll: fastmcp_events.EventPoll,
    ) -> fastmcp_events.EventBatch:
        filters = {
            'project_slug': poll.arguments['project'],
            'environment_slug': poll.arguments['environment'],
            'entry_type': poll.arguments['entry_type'],
        }
        return await read(
            poll, 'operations-log/feed', filters, _operation_event
        )

    return events
