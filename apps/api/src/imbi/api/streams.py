"""Shared steps of the Valkey stream consumers.

Each work queue (deployment-sync, pr-sync, commit-sync, release-promote,
score-recompute) is one stream with one consumer group.  These helpers
hold the parts that must behave the same in all of them:

* The group is created at ``'0'``, and again when a read reports
  ``NOGROUP``.  The group lives in the stream key, so a missing group
  means a new stream or a lost key, and each entry in it is new work.
* Reads and reclaims take 1 entry at a time.  An entry that waits in a
  batch has no claim renewal, so another worker can claim it.
* A running entry renews its claim with ``XCLAIM JUSTID``, which does
  not increase the delivery count.
* A rate-limited entry gets its delivery count set to 0, so pauses do
  not dead-letter it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import typing
from collections import abc

from valkey import asyncio as valkey

LOGGER = logging.getLogger(__name__)

Entry = tuple[bytes, abc.Mapping[bytes | str, bytes | str]]

#: Where the next XAUTOCLAIM of each (stream, group, consumer) starts.
_claim_cursors: dict[tuple[str, str, str], bytes | str] = {}


def consumer_name(prefix: str) -> str:
    """A consumer name for this process: *prefix*, host name and PID.

    Each process must use its own name.  Valkey keeps one pending
    entries list for each name, so processes that share a name also
    share claim renewals and cannot reclaim the entries of a dead peer.
    """
    return f'{prefix}-{socket.gethostname()}-{os.getpid()}'


async def ensure_group(client: valkey.Valkey, stream: str, group: str) -> None:
    """Create *group* on *stream*.  Logs a failure; never raises."""
    try:
        await client.xgroup_create(stream, group, id='0', mkstream=True)
    except Exception as err:  # noqa: BLE001
        if 'BUSYGROUP' not in str(err):
            LOGGER.warning('xgroup_create of %s failed: %s', stream, err)


async def read_new(
    client: valkey.Valkey,
    stream: str,
    group: str,
    consumer: str,
    count: int = 1,
    block: bool = True,
) -> list[Entry]:
    """Read up to *count* new entries; ``[]`` after a failed read.

    With *block*, wait up to 2 seconds for an entry.  A caller that
    just reclaimed a stale entry reads without a wait, so a backlog of
    stale entries does not pay 2 seconds for each entry.
    """
    try:
        response = await client.xreadgroup(
            group,
            consumer,
            {stream: '>'},
            count=count,
            block=2000 if block else None,
        )
    except Exception as err:
        LOGGER.exception('xreadgroup of %s failed', stream)
        if 'NOGROUP' in str(err):
            await ensure_group(client, stream, group)
        await asyncio.sleep(1)
        return []
    return [
        entry
        for _stream, entries in typing.cast(
            'list[tuple[object, list[Entry]]]', response or []
        )
        for entry in entries
    ]


async def claim_stale(
    client: valkey.Valkey,
    stream: str,
    group: str,
    consumer: str,
    min_idle_ms: int,
    count: int = 1,
) -> list[Entry]:
    """Claim up to *count* entries idle for *min_idle_ms* or more.

    XAUTOCLAIM examines at most 10 x *count* pending entries in a call.
    Each call starts at the cursor the last call gave back, so a stale
    entry behind many live entries is found in a later call.
    """
    key = (stream, group, consumer)
    try:
        result = await client.xautoclaim(
            stream,
            group,
            consumer,
            min_idle_time=min_idle_ms,
            start_id=_claim_cursors.get(key, '0-0'),
            count=count,
        )
    except Exception as err:  # noqa: BLE001
        LOGGER.debug('xautoclaim of %s failed: %s', stream, err)
        _claim_cursors.pop(key, None)
        return []
    if isinstance(result, (list, tuple)) and len(result) >= 2:  # type: ignore[arg-type]
        _claim_cursors[key] = result[0]  # type: ignore[index]
        msgs: object = result[1]  # type: ignore[index]
        if isinstance(msgs, list):
            return msgs  # type: ignore[return-value]
    return []


async def _renew(
    client: valkey.Valkey,
    stream: str,
    group: str,
    consumer: str,
    msg_id: bytes,
    interval: float,
) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await client.xclaim(
                stream,
                group,
                consumer,
                min_idle_time=0,
                message_ids=[msg_id],
                justid=True,
            )
        except Exception as err:  # noqa: BLE001
            LOGGER.debug('claim renewal failed for %s: %s', msg_id, err)


@contextlib.asynccontextmanager
async def renewed_claim(
    client: valkey.Valkey,
    stream: str,
    group: str,
    consumer: str,
    msg_id: bytes,
    interval: float,
) -> abc.AsyncGenerator[None]:
    """Renew the claim on *msg_id* every *interval* seconds in the block.

    A job that runs longer than the reclaim idle time keeps its claim,
    so no other worker runs it a second time.
    """
    task = asyncio.ensure_future(
        _renew(client, stream, group, consumer, msg_id, interval)
    )
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def reset_deliveries(
    client: valkey.Valkey,
    stream: str,
    group: str,
    consumer: str,
    msg_id: bytes,
) -> None:
    """Set the delivery count of *msg_id* to 0 (best-effort).

    For a rate limit: it is not a failed delivery, so pauses must not
    move the entry toward the dead-letter limit.
    """
    with contextlib.suppress(Exception):
        await client.xclaim(
            stream,
            group,
            consumer,
            min_idle_time=0,
            message_ids=[msg_id],
            retrycount=0,
            justid=True,
        )


async def delivery_count(
    client: valkey.Valkey, stream: str, group: str, msg_id: bytes
) -> int | None:
    """How many times *msg_id* was delivered; ``None`` when unknown."""
    try:
        info = await client.xpending_range(
            stream, group, min=msg_id, max=msg_id, count=1
        )
    except Exception:  # noqa: BLE001
        return None
    if not info:
        return None
    entry: object = info[0]  # type: ignore[index]
    raw: object = None
    if isinstance(entry, dict):
        raw = entry.get('times_delivered')  # type: ignore[union-attr]
    elif isinstance(entry, (list, tuple)) and len(entry) >= 4:  # type: ignore[arg-type]
        raw = entry[3]  # type: ignore[index]
    return None if raw is None else int(typing.cast(str, raw))
