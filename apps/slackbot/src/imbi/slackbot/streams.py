"""Read a Valkey stream that imbi-api writes for the slackbot.

Each Slack workspace has its own consumer group, so that each bot reads
every entry and acts on the entries of its organization. An entry that
a consumer read and did not ack is claimed again after
:data:`CLAIM_IDLE_MS`, for example when its pod stopped.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import typing
from collections import abc

import orjson

from imbi.common import valkey

LOGGER = logging.getLogger(__name__)

type Entry = dict[str, typing.Any]

#: Less than the socket timeout of the Valkey client (5 seconds), so an
#: empty poll returns before the socket times out.
BLOCK_MS = 2000
CLAIM_IDLE_MS = 60_000


class Retry(Exception):
    """Do not ack the entry, so that it is claimed again after
    :data:`CLAIM_IDLE_MS`."""


async def create_group(client: typing.Any, stream: str, group: str) -> None:
    """Create ``group`` at the end of ``stream``; an existing group
    stays."""
    try:
        await client.xgroup_create(stream, group, id='$', mkstream=True)
    except Exception as err:
        if 'BUSYGROUP' not in str(err):
            raise


async def consume(
    stream: str,
    group: str,
    field: str,
    handle: abc.Callable[[Entry], abc.Awaitable[None]],
    setup: abc.Callable[[typing.Any, str], abc.Awaitable[None]],
) -> None:
    """Give each entry of ``stream`` (the JSON in ``field``) to
    ``handle`` until the task is cancelled. ``setup`` creates the
    group. An entry is acked after ``handle``, also when it fails,
    except on :class:`Retry`."""
    # One name per process: processes that share a name share a
    # pending entries list and cannot reclaim the entries of a dead peer.
    consumer = f'{socket.gethostname()}-{os.getpid()}'
    ready = False
    while True:
        try:
            # Inside the loop, so that the consumer starts when Valkey
            # is not ready yet.
            client = valkey.get_client()
            if not ready:
                await setup(client, group)
                ready = True
            _, claimed, *_ = await client.xautoclaim(
                stream, group, consumer, CLAIM_IDLE_MS, count=10
            )
            response: list[typing.Any] = (
                await client.xreadgroup(
                    group, consumer, {stream: '>'}, count=10, block=BLOCK_MS
                )
                or []
            )
            for message_id, fields in [
                *claimed,
                *(m for _, ms in response for m in ms),
            ]:
                try:
                    raw = fields.get(field.encode()) or fields.get(field)
                    await handle(orjson.loads(raw))
                except Retry as err:
                    LOGGER.warning('Will handle %s again: %s', message_id, err)
                    continue
                except Exception:
                    LOGGER.exception('Could not handle %s', message_id)
                # ponytail: a failed entry is not tried again. Imbi
                # stays correct in the UI.
                await client.xack(stream, group, message_id)
        except Exception:
            LOGGER.exception('Could not read %s', stream)
            ready = False
            await asyncio.sleep(5)
