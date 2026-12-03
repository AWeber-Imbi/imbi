"""The Anthropic clients of the AI assistant: each model call goes through
imbi-api (:mod:`imbi.common.llm.proxy`, #1046)."""

import logging
import typing

import anthropic

from imbi.assistant import settings
from imbi.common.llm import observability, proxy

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

    service = settings.get_assistant_settings()
    if not service.enabled:
        LOGGER.info('AI assistant is disabled')
        return
    if not service.api_token:
        LOGGER.warning(
            'AI assistant enabled but IMBI_ASSISTANT_API_TOKEN is not set'
        )
        return
    _clients = proxy.ProxyClients(
        service.api_base_url,
        service.api_token,
        observability.client_class(),
    )
    LOGGER.info('AI assistant calls models through imbi-api')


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
            'AI assistant client not initialized. '
            'Check that IMBI_ASSISTANT_API_TOKEN is set.'
        )
    return _clients.client_for(user, org, ai_model_id)


def is_available() -> bool:
    """Check if the clients are available."""
    return _clients is not None
