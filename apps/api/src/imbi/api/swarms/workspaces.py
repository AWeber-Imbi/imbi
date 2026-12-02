"""The workspace archives of failed project runs (ADR 0029, resume).

With the run option ``keep_workspace_on_failure``, the runner of a
project run that failed in an action uploads its workspace as a gzip
tar archive. Imbi stores it in object storage and writes the manifest
on the project run. A "Resume" attempt downloads it. Each archive is
deleted :data:`RETENTION` after the upload.
"""

import datetime
import logging
import typing
import uuid

from imbi.api.swarms import store as swarm_store
from imbi.swarm import workspace

if typing.TYPE_CHECKING:
    from imbi.api.storage import StorageClient

LOGGER = logging.getLogger(__name__)

#: How long an archive stays.
RETENTION = datetime.timedelta(days=7)
#: The largest archive, as the engine.
MAX_BYTES = workspace.MAX_ARCHIVE_BYTES
#: The archive format of this engine; a resume refuses another one.
FORMAT = workspace.FORMAT
CONTENT_TYPE = 'application/gzip'


def key(organization_id: str, project_run_id: uuid.UUID) -> str:
    return f'swarms/{organization_id}/workspaces/{project_run_id}.tar.gz'


def expired(manifest: dict[str, str] | None) -> bool:
    return manifest is None or datetime.datetime.fromisoformat(
        manifest['expires_at']
    ) <= datetime.datetime.now(datetime.UTC)


async def delete(client: StorageClient, keys: list[str]) -> list[str]:
    """Delete archives; return the keys deleted. A failure is logged,
    and that object stays."""
    deleted: list[str] = []
    for name in keys:
        try:
            await client.delete(name)
        except Exception:  # noqa: BLE001 - the next purge retries
            LOGGER.warning('Delete of %s failed', name, exc_info=True)
        else:
            deleted.append(name)
    return deleted


async def purge(store: swarm_store.SwarmStore) -> None:
    """Delete the expired archives, then their manifests."""
    rows = await store.expired_workspaces()
    if not rows:
        return
    # imbi.api.storage imports the lifespans, which import this module.
    from imbi.api.storage import StorageClient

    # ponytail: a client for each purge that finds archives; the sweep
    # cannot see the storage lifespan. An S3 lifecycle rule on the
    # prefix could replace this purge.
    client = StorageClient()
    await client.initialize()
    try:
        deleted = await delete(client, [row['key'] for row in rows])
    finally:
        await client.aclose()
    await store.clear_workspaces(
        [row['id'] for row in rows if row['key'] in deleted]
    )
