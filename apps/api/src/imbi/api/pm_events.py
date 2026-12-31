"""Tell the open pages of an initiative that its PM agent data changed
(ADR 0023). Call these after the write commits."""

import logging
import uuid

from imbi.api import realtime as server
from imbi.common import graph, realtime

LOGGER = logging.getLogger(__name__)


async def publish(
    org_slug: str, key: str, actor: str, *resources: str
) -> None:
    topic = server.initiative_topic(org_slug, key)
    for resource in resources:
        await realtime.publish(
            topic,
            realtime.Invalidate(topic=topic, resource=resource, actor=actor),
        )


async def publish_for(
    db: graph.Graph,
    org_slug: str,
    org_id: str,
    initiative_id: uuid.UUID,
    actor: str,
    *resources: str,
) -> None:
    """As :func:`publish`, for a caller that has the id only. It never
    raises: the write is done."""
    try:
        async with db.pool.connection() as conn:
            cursor = await conn.execute(
                'SELECT key FROM tickets.initiatives'
                ' WHERE organization_id = %s AND id = %s',
                (org_id, initiative_id),
            )
            found = await cursor.fetchone()
    except Exception:  # noqa: BLE001 -- the pages read the data later
        LOGGER.warning('Failed to read the initiative', exc_info=True)
        return
    if found:
        await publish(org_slug, found[0], actor, *resources)
