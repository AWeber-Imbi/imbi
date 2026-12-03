"""FastAPI dependency injection for email subsystem."""

import typing

import fastapi

from imbi.common.lifespan import InjectLifespan

from .client import EmailClient
from .templates import TemplateManager


def _get_email_client(
    context: InjectLifespan,
) -> EmailClient:
    # Imported here: the lifespans import the endpoints, and an endpoint
    # that uses these dependencies imports this package.
    from imbi.api import lifespans

    client, _ = context.get_state(lifespans.email_hook)
    return client


def _get_template_manager(
    context: InjectLifespan,
) -> TemplateManager:
    from imbi.api import lifespans

    _, templates = context.get_state(lifespans.email_hook)
    return templates


InjectEmailClient = typing.Annotated[
    EmailClient, fastapi.Depends(_get_email_client)
]

InjectTemplateManager = typing.Annotated[
    TemplateManager, fastapi.Depends(_get_template_manager)
]
