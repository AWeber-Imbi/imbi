"""The Anthropic clients of a service that calls models through imbi-api.

The assistant and the Slack bot call each model through
``POST <imbi-api>/ai/v1/messages`` (ADR 0018, #1046) with the API key of
their service account. imbi-api finds the model and the credential of
its provider, so the services have no provider credential. The headers
name the user, the organization, and the AIModel of the call.
"""

import anthropic
import httpx

from imbi.common.llm import observability

#: The email of the user of the call.
USER_HEADER = 'X-Imbi-User'
#: The slug of the organization of the call.
ORG_HEADER = 'X-Imbi-Org'
#: The id of the AIModel node of the call (optional).
MODEL_HEADER = 'X-Imbi-AI-Model'


class ProxyClients:
    """Makes one light client for each call, on one shared connection
    pool. ``client_class`` is a subclass to use instead, such as the
    PostHog wrapper for AI observability. ``http_client`` replaces the
    pool (a test seam)."""

    def __init__(
        self,
        api_base_url: str,
        api_token: str,
        client_class: type[anthropic.AsyncAnthropic] = (
            anthropic.AsyncAnthropic
        ),
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = f'{api_base_url.rstrip("/")}/ai'
        self._api_token = api_token
        self._client_class = client_class
        # The default client of the SDK follows redirects.
        self._http = http_client or anthropic.DefaultAsyncHttpxClient(
            follow_redirects=False
        )

    @property
    def observed(self) -> bool:
        """The clients are the PostHog wrapper."""
        return observability.observed(self._client_class)

    def client_for(
        self, user: str, org: str, ai_model_id: str | None
    ) -> anthropic.AsyncAnthropic:
        """Return a client for a call for ``user`` in the organization
        with the slug ``org``. ``ai_model_id`` is the AIModel node of the
        call; ``None``: imbi-api finds the model from the ``model`` of
        the call."""
        headers = {USER_HEADER: user, ORG_HEADER: org}
        if ai_model_id is not None:
            headers[MODEL_HEADER] = ai_model_id
        return self._client_class(
            auth_token=self._api_token,
            base_url=self._base_url,
            default_headers=headers,
            http_client=self._http,
        )

    async def aclose(self) -> None:
        await self._http.aclose()
