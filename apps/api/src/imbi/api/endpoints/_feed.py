"""Oldest-first feeds of an organization's ClickHouse logs.

A list endpoint pages from the newest row back. A feed goes forward from
a position, for a client that asks "what happened since?", such as the
MCP events of imbi-mcp. With no position, a feed returns no rows and the
current position.

A position is ``(microseconds, tie)``: the time a row was written, and a
string that orders the rows of one microsecond.
"""

import datetime
import typing

import fastapi
import pydantic

from imbi.api.endpoints._pagination import (
    decode_keyset,
    encode_keyset,
    parse_iso,
)
from imbi.common import clickhouse

#: How old a row must be before a feed returns it. A row gets its time
#: before it reaches ClickHouse, so a newer row can arrive first, and a
#: client that moved past it would never get the older row.
# ponytail: fixed delay. A row that the sink writes later than this, after
# a newer row was read, is missed; add an ingest-time column if it matters.
SETTLE = datetime.timedelta(seconds=10)

#: How far behind the present the position of a feed with no new rows is.
#: It is not the present, so that a late row is not missed, and it moves,
#: so that a quiet feed does not read more on each poll.
LATE = datetime.timedelta(minutes=5)

#: Sort before and after each tie.
_START = '!'
_END = '~'

Limit = typing.Annotated[int, fastapi.Query(ge=1, le=500)]


class FeedPage[T](pydantic.BaseModel):
    """The rows after a position, oldest first."""

    data: list[T]
    #: Give this as ``after`` to read the next rows.
    cursor: str
    has_more: bool
    #: ``since`` is later than ``after``, so rows can be left out.
    truncated: bool


def _micros(value: datetime.datetime) -> int:
    """Return the start of the millisecond of ``value``, in microseconds.

    Some logs record a time in milliseconds. A row written just after
    ``value`` can have an earlier time than it, but not than this.
    """
    epoch = datetime.datetime(1970, 1, 1, tzinfo=datetime.UTC)
    return (value - epoch) // datetime.timedelta(milliseconds=1) * 1000


def _position(after: str) -> tuple[int, str]:
    decoded = decode_keyset(after)
    if decoded is None or not (
        decoded[0].isascii() and decoded[0].isdigit() and len(decoded[0]) < 19
    ):
        raise fastapi.HTTPException(status_code=400, detail='Invalid cursor')
    return int(decoded[0]), decoded[1]


async def read(
    sql: str,
    params: dict[str, typing.Any],
    *,
    after: str | None,
    since: str | None,
    limit: int,
) -> dict[str, typing.Any]:
    """Return one :class:`FeedPage` body.

    ``sql`` selects the columns ``position`` (Int64 microseconds) and
    ``tie`` with the others. It filters on ``{after_position:Int64}``,
    ``{after_tie:String}``, and ``{until_position:Int64}``, and limits to
    ``{row_limit:UInt32}`` rows.

    Raises:
        400: ``after`` or ``since`` is not valid.

    """
    now = datetime.datetime.now(datetime.UTC)
    oldest = _micros(parse_iso(since, 'since')) if since else None
    if after is None:
        return {
            'data': [],
            'cursor': encode_keyset(str(_micros(now)), _START),
            'has_more': False,
            'truncated': False,
        }
    position, tie = _position(after)
    truncated = oldest is not None and oldest > position
    if oldest is not None and truncated:
        position, tie = oldest, _START
    rows = await clickhouse.query(
        sql,
        {
            **params,
            'after_position': position,
            'after_tie': tie,
            'until_position': _micros(now - SETTLE),
            'row_limit': limit + 1,
        },
    )
    has_more = len(rows) > limit
    rows = rows[:limit]
    if rows:
        position, tie = rows[-1]['position'], rows[-1]['tie']
    elif (grace := _micros(now - LATE)) > position:
        position, tie = grace, _END
    return {
        'data': rows,
        'cursor': encode_keyset(str(position), tie),
        'has_more': has_more,
        'truncated': truncated,
    }
