"""The Anthropic clients of the Slack bot: each model call goes through
imbi-api (:mod:`imbi.common.llm.proxy`, #1046)."""

import logging
import typing

import anthropic

from imbi.common.llm import observability, proxy
from imbi.slackbot import settings

LOGGER = logging.getLogger(__name__)

_clients: proxy.ProxyClients | None = None


def tracking(
    user_email: str, trace_id: str, session_id: str
) -> dict[str, typing.Any]:
    """Keyword arguments that link an LLM call to a user, a trace (one
    turn), and a session (the conversation).

    Empty when AI observability is off: the plain client does not take
    them. Privacy mode is set on the PostHog client
    (``POSTHOG_AI_PRIVACY_MODE``).
    """
    return observability.tracking_if(
        _clients is not None and _clients.observed,
        user_email,
        trace_id,
        session_id,
    )


async def initialize() -> None:
    """Open the clients. Non-fatal if the service is off or has no API
    token."""
    global _clients

    await aclose()

    service = settings.get_slackbot_settings()
    if not service.enabled:
        LOGGER.info('Slack bot is disabled')
        return
    if not service.api_token:
        LOGGER.warning(
            'Slack bot enabled but IMBI_SLACKBOT_API_TOKEN is not set'
        )
        return
    _clients = proxy.ProxyClients(
        service.api_base_url,
        service.api_token,
        observability.client_class(),
    )
    LOGGER.info('Slack bot calls models through imbi-api')


async def aclose() -> None:
    """Close the clients."""
    global _clients
    if _clients is not None:
        await _clients.aclose()
        _clients = None


def client_for(
    user: str, org: str, ai_model_id: str | None
) -> anthropic.AsyncAnthropic:
    """See :meth:`imbi.common.llm.proxy.ProxyClients.client_for`.

    Raises:
        RuntimeError: The clients are not initialized.

    """
    if _clients is None:
        raise RuntimeError(
            'Slack bot client not initialized. '
            'Check that IMBI_SLACKBOT_API_TOKEN is set.'
        )
    return _clients.client_for(user, org, ai_model_id)


async def decide(
    user: str,
    org: str,
    model: str,
    state: object,
    questions: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    """See :meth:`imbi.common.llm.proxy.ProxyClients.decide`.

    Raises:
        RuntimeError: The clients are not initialized.

    """
    if _clients is None:
        raise RuntimeError('Slack bot client not initialized.')
    return await _clients.decide(user, org, model, state, questions)


def is_available() -> bool:
    """Check if the clients are available."""
    return _clients is not None
