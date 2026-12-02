"""FastAPI dependency injection for StorageClient."""

import typing

import fastapi

from imbi.common.lifespan import InjectLifespan

from .client import StorageClient


def _get_storage_client(
    context: InjectLifespan,
) -> StorageClient:
    # Not at the top: lifespans imports the endpoints, and the upload
    # endpoints import this module.
    from imbi.api import lifespans

    return context.get_state(lifespans.storage_hook)


InjectStorageClient = typing.Annotated[
    StorageClient, fastapi.Depends(_get_storage_client)
]
