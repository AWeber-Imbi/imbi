"""Publish events to the open pages of the UI (ADR 0023).

A writer calls :func:`publish` after its write commits. The event goes
to the Valkey pub/sub channel of its topic, and each imbi-api process
sends it to its sockets that subscribe to the topic. An event names
what changed; it never carries the data.
"""

import logging
import typing

import prometheus_client
import pydantic

from imbi.common import valkey

LOGGER = logging.getLogger(__name__)

CHANNEL_PREFIX = 'imbi:rt:'
#: The internal channel of permission changes. No browser can
#: subscribe to it.
PERMISSIONS_CHANNEL = CHANNEL_PREFIX + 'permissions'

PUBLISHED = prometheus_client.Counter(
    'imbi_realtime_published_total',
    'Events published to the realtime channel.',
    ['topic_type'],
)
PUBLISH_ERRORS = prometheus_client.Counter(
    'imbi_realtime_publish_errors_total',
    'Events that failed to publish to the realtime channel.',
    ['topic_type'],
)


class Invalidate(pydantic.BaseModel):
    """A resource of a topic changed."""

    type: typing.Literal['invalidate'] = 'invalidate'
    topic: str
    resource: str
    actor: str


def channel(topic: str) -> str:
    return CHANNEL_PREFIX + topic


async def publish(topic: str, event: pydantic.BaseModel) -> None:
    """Publish ``event`` on ``topic``. It never raises: an open page
    that misses an event reads the data again later."""
    await _send(
        channel(topic), event.model_dump_json(), topic.partition(':')[0]
    )


async def publish_permissions() -> None:
    """Tell each imbi-api process to check its subscriptions again."""
    await _send(PERMISSIONS_CHANNEL, '{}', 'permissions')


async def _send(name: str, payload: str, topic_type: str) -> None:
    error: Exception | None = None
    for _ in range(2):
        try:
            await valkey.get_client().publish(name, payload)  # pyright: ignore[reportUnknownMemberType]
        except Exception as exc:  # noqa: BLE001 -- publish never raises
            error = exc
        else:
            PUBLISHED.labels(topic_type).inc()
            return
    PUBLISH_ERRORS.labels(topic_type).inc()
    LOGGER.warning('Failed to publish to %s: %s', name, error)
