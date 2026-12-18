"""The nightly sweep of agent memory (ADR 0036).

It removes each line that ends with ``(until <date>)`` when the date has
passed. Every instance runs the loop, and a second sweep changes nothing.
The memory of a deleted subject goes with :mod:`imbi.api.orphan_purge`.
"""

import asyncio
import logging

import psycopg

from imbi.api import memory
from imbi.api.memory import files
from imbi.common import graph

LOGGER = logging.getLogger(__name__)

SWEEP_INTERVAL_SECONDS = 24 * 60 * 60
#: A deploy starts every instance at once.
_FIRST_SWEEP_SECONDS = 10 * 60
_SYSTEM = memory.Author('imbi', 'agent', {'kind': 'system'})


async def remove_expired(db: graph.Graph) -> int:
    """Remove the lines with a date that has passed. Return the number of
    files that changed."""
    changed = 0
    now = memory.now()

    def change(row: memory.Row | None) -> str | None:
        return files.unexpired(row['content'], now) if row else None

    for row in await memory.fetch(
        db,
        'SELECT id, organization_id, path, content, version'
        " FROM memory.files WHERE content LIKE '%(until %'",
    ):
        if change(row) == row['content']:
            continue
        try:
            await memory.edit(
                db,
                row['organization_id'],
                row['path'],
                change,
                _SYSTEM,
                row['version'],
                by_id=True,
            )
            changed += 1
        except (ValueError, psycopg.Error) as err:
            # Another edit came first: the next sweep does it.
            LOGGER.info('No sweep of %s: %s', row['path'], err)
    return changed


async def run(db: graph.Graph) -> None:
    """Sweep each night until cancelled."""
    await asyncio.sleep(_FIRST_SWEEP_SECONDS)
    while True:
        try:
            LOGGER.info(
                'Memory sweep: %s files lost expired lines',
                await remove_expired(db),
            )
        except Exception:  # noqa: BLE001 - the next sweep tries again
            LOGGER.warning('The memory sweep failed', exc_info=True)
        await asyncio.sleep(SWEEP_INTERVAL_SECONDS)
