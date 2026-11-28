"""The Anthropic clients of the AI assistant.

The assistant calls each model through imbi-api
(``POST <imbi-api>/ai/v1/messages``, #1046) with the API key of its
service account. imbi-api finds the model and the credential of its
provider, so the assistant has no provider credential.
"""

import logging
import typing

import anthropic

from imbi.assistant import settings
from imbi.common.llm import observability

LOGGER = logging.getLogger(__name__)

#: The connection pool that each client of :func:`client_for` shares.
_http: anthropic.DefaultAsyncHttpxClient | None = None
_client_class: type[anthropic.AsyncAnthropic] = anthropic.AsyncAnthropic


def tracking(user_email: str, conversation_id: str) -> dict[str, typing.Any]:
    """Keyword arguments that link an LLM call to a user and conversation.

    Empty when AI observability is off: the plain client does not take
    them. Privacy mode is set on the PostHog client
    (``POSTHOG_AI_PRIVACY_MODE``).
    """
    if _client_class is anthropic.AsyncAnthropic:
        return {}
    return observability.tracking(user_email, conversation_id)


async def initialize() -> None:
    """Open the connection pool of the clients.

    Non-fatal if the assistant is disabled or has no API token.

    """
    global _http, _client_class

    await aclose()

    assistant_settings = settings.get_assistant_settings()

    if not assistant_settings.enabled:
        LOGGER.info('AI assistant is disabled')
        return

    if not assistant_settings.api_token:
        LOGGER.warning(
            'AI assistant enabled but IMBI_ASSISTANT_API_TOKEN is not set'
        )
        return

    _client_class = observability.client_class()
    # The default client of the SDK follows redirects.
    _http = anthropic.DefaultAsyncHttpxClient(follow_redirects=False)
    LOGGER.info('AI assistant calls models through imbi-api')


async def aclose() -> None:
    """Close the connection pool of the clients."""
    global _http, _client_class
    _client_class = anthropic.AsyncAnthropic
    if _http is not None:
        await _http.aclose()
        _http = None
        LOGGER.debug('AI assistant client closed')


def client_for(
    user: str, org: str, ai_model_id: str | None
) -> anthropic.AsyncAnthropic:
    """Return a client for a call for ``user`` in the organization with
    the slug ``org``. ``ai_model_id`` is the AIModel node of the call;
    ``None``: imbi-api finds the model from the ``model`` of the call.

    Raises:
        RuntimeError: The client is not initialized.

    """
    if _http is None:
        raise RuntimeError(
            'AI assistant client not initialized. '
            'Check that IMBI_ASSISTANT_ENABLED=true '
            'and IMBI_ASSISTANT_API_TOKEN is set.'
        )
    assistant_settings = settings.get_assistant_settings()
    headers = {'X-Imbi-User': user, 'X-Imbi-Org': org}
    if ai_model_id is not None:
        headers['X-Imbi-AI-Model'] = ai_model_id
    return _client_class(
        auth_token=assistant_settings.api_token,
        base_url=f'{assistant_settings.api_base_url.rstrip("/")}/ai',
        default_headers=headers,
        http_client=_http,
    )


def is_available() -> bool:
    """Check if the AI assistant client is available."""
    return _http is not None
