"""Create the scheduler's Postgres schema from ``schemata.toml``.

The DDL itself lives in :mod:`imbi.common.relational`, which other plain
Postgres schemas share.
"""

import logging
import pathlib
import typing

from imbi.common import pauses, relational
from imbi.scheduler import settings

LOGGER = logging.getLogger(__name__)

SCHEMATA_PATH = pathlib.Path(__file__).parent / 'schemata.toml'


def load_schemata() -> dict[str, typing.Any]:
    """Return the parsed schema definition."""
    return relational.load_schemata(SCHEMATA_PATH)


async def initialize() -> None:
    """Create the scheduler schema, tables, and indexes.

    The advisory lock is keyed on the schema name so two deployments using
    different schemas in one database do not queue behind each other.
    """
    schema = settings.Scheduler().schema_name
    schemata = load_schemata()
    # The steps name the schema as {schema}, because a deployment chooses it.
    quoted = '"' + schema.replace('"', '""') + '"'
    for step in schemata.get('steps', []):
        step['when'] = step['when'].replace('{schema}', quoted)
        step['sql'] = [s.replace('{schema}', quoted) for s in step['sql']]
    await relational.initialize(
        schema, schemata, f'imbi.scheduler.initialize.{schema}'
    )
    await pauses.initialize()
    # The writes of a task take the organization lock (Tasks.create).
    await relational.initialize_deleted_organizations()
    LOGGER.info('Scheduler schema %r initialized', schema)
