"""The client-credential token of a service account.

imbi-pm, imbi-scheduler, and imbi-workflows call imbi-api as their own
service accounts. Each gets a token from ``/auth/token`` with its client
id and secret, keeps it, and gets a new one a minute before it expires
or after imbi-api refuses it.
"""

import asyncio
import datetime
import logging
import typing

import httpx
import pydantic

LOGGER = logging.getLogger(__name__)

TOKEN_PATH = '/auth/token'
#: Get a new token this long before the token expires, so a call never
#: starts with a token that is about to expire.
REFRESH_MARGIN = datetime.timedelta(seconds=60)
#: The lifetime when the token response has no ``expires_in``.
DEFAULT_LIFETIME = 900
HTTP_OK = 200


class TokenError(httpx.HTTPError):
    """Imbi gave no token. An :class:`httpx.HTTPError`, so a caller that
    handles a failed call handles it too.

    ``code`` is ``not_configured``, ``token_http_<status>``, or
    ``token_invalid``. ``status_code`` is the status of the token
    response, ``None`` when there was no request.
    """

    def __init__(
        self, code: str, message: str, status_code: int | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class ClientCredentials:
    """Gets and keeps the token of a service account.

    Not ``external_mcp.OAuthClientCredentialsAuth``: that one is an
    ``httpx.Auth`` for an external server, with a scope. The callers of
    this one send the token themselves and need its error codes.

    A transport error from the token request is not caught: it is an
    :class:`httpx.HTTPError`.
    """

    def __init__(
        self,
        client: httpx.AsyncClient,
        api_base_url: str,
        client_id: str | None,
        client_secret: pydantic.SecretStr | None,
        name: str,
    ) -> None:
        """``name`` is the service, for the ``not_configured`` error,
        for example ``IMBI_PM_SA``."""
        self._client = client
        self._url = api_base_url + TOKEN_PATH
        self._client_id = client_id
        self._client_secret = client_secret
        self._name = name
        self._token: str | None = None
        self._expires_at: datetime.datetime | None = None
        #: When the token endpoint last sent a response.
        self.responded_at: datetime.datetime | None = None
        #: One request at a time: callers that wait get its token.
        self._lock = asyncio.Lock()

    def _fresh(self) -> str | None:
        now = datetime.datetime.now(datetime.UTC)
        if self._expires_at is not None and now + REFRESH_MARGIN < (
            self._expires_at
        ):
            return self._token
        return None

    async def token(self) -> str:
        """Return a valid token. Get a new one when necessary.

        Raises:
            TokenError: The credential is not set, or the token response
                is not a success with a token.
            httpx.HTTPError: The token request failed.

        """
        if token := self._fresh():
            return token
        async with self._lock:
            return self._fresh() or await self._fetch()

    def invalidate(self) -> None:
        """Drop the token: imbi-api refused it (a rotated secret or a
        revoked token). The next call gets a new one."""
        self._token = None
        self._expires_at = None

    async def _fetch(self) -> str:
        if not (self._client_id and self._client_secret):
            raise TokenError(
                'not_configured',
                f'the service account is not configured '
                f'({self._name}_CLIENT_ID / _SECRET)',
            )
        now = datetime.datetime.now(datetime.UTC)
        response = await self._client.post(
            self._url,
            data={
                'grant_type': 'client_credentials',
                'client_id': self._client_id,
                # Without get_secret_value, the request sends asterisks.
                'client_secret': self._client_secret.get_secret_value(),
            },
        )
        self.responded_at = datetime.datetime.now(datetime.UTC)
        status = response.status_code
        if status != HTTP_OK:
            raise TokenError(
                f'token_http_{status}',
                f'the token request returned {status}',
                status,
            )
        try:
            body: typing.Any = response.json()
            token = body['access_token']
            lifetime = int(body.get('expires_in', DEFAULT_LIFETIME))
        except (AttributeError, KeyError, TypeError, ValueError) as err:
            raise TokenError(
                'token_invalid',
                f'the token response is not valid: {err}',
                status,
            ) from err
        # A JSON number under access_token is truthy, and httpx would
        # send it as the bearer.
        if not isinstance(token, str) or not token:
            raise TokenError(
                'token_invalid',
                'the token response has no access_token',
                status,
            )
        # Both together, after every check: a bad response does not
        # leave a token that seems fresh.
        self._token = token
        self._expires_at = now + datetime.timedelta(seconds=lifetime)
        LOGGER.debug('%s token valid until %s', self._name, self._expires_at)
        return token
