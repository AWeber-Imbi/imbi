# Moved from imbi-automations (ADR 0029): typed for mypy, not yet for
# basedpyright.
# pyright: reportMissingTypeArgument=false, reportUnknownParameterType=false
# ruff: noqa: RUF012, TC002
"""Base HTTP client that sends each request through the broker.

Provides base HTTP client classes using httpx with a singleton pattern,
custom headers, and error handling. The transport comes from the broker
(``imbi.swarm.broker``): the client holds no credential, and the runner
adds it. Each write is reported as an external write.
"""

import asyncio
import contextlib
import datetime
import email.utils
import http
import logging
import typing

import httpx
import pydantic

from imbi.swarm import __version__, broker, models, utils

LOGGER = logging.getLogger(__name__)

HTTPStatus = http.HTTPStatus

# Errors that occur before the request is sent. Only these are safe to
# retry for a request that is not idempotent.
_NOT_SENT_ERRORS = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
)
NOT_IDEMPOTENT_METHODS = frozenset({'POST', 'PATCH'})


def _retry_after(value: str) -> float | None:
    """Return the seconds of a ``Retry-After`` value (seconds or HTTP-date)."""
    with contextlib.suppress(ValueError):
        return float(value)
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.UTC)
    return (when - datetime.datetime.now(datetime.UTC)).total_seconds()


def answer(
    response: httpx.Response, model: type[pydantic.BaseModel] | None = None
) -> typing.Any:
    """Return the JSON answer of a request, or ``model`` made from it.

    For a write that a dry run did not do, return a ``broker.DryRunValue``.
    Each use of it raises ``errors.SkippedInDryRun``, so the action that
    reads the answer ends as "skipped in a dry run".
    """
    if broker.would_write(response):
        request = response.request
        return broker.DryRunValue(f'{request.method} {request.url.path}')
    if not response.content:
        return None
    data = response.json()
    return model.model_validate(data) if model else data


class HTTPClient:
    """Wrapper for httpx that sets the broker transport and headers."""

    _headers: typing.ClassVar[dict[str, str]] = {
        'Content-Type': 'application/json',
        'User-Agent': f'imbi-swarm/{__version__}',
    }
    _instances: typing.ClassVar[dict[type, typing.Any]] = {}

    def __init__(self, configuration: models.Configuration) -> None:
        self.http_client = httpx.AsyncClient(
            headers=self._headers,
            timeout=30.0,
            transport=configuration.broker.transport(),
            event_hooks={'response': [broker.report_write]},
        )
        self._cache: dict[typing.Hashable, typing.Any] = {}

    async def _cached(
        self,
        key: typing.Hashable,
        load: typing.Callable[[], typing.Awaitable[typing.Any]],
    ) -> typing.Any:
        """Return the answer of ``load`` for ``key``, loaded once.

        The cache lives as long as this instance: one project run. An
        error is not cached.
        """
        if key not in self._cache:
            self._cache[key] = await load()
        return self._cache[key]

    @classmethod
    def get_instance(cls, config: models.Configuration) -> typing.Self:
        """Return the instance of this class, made from ``config``.

        There is one project run per process (``entrypoints.run_project``
        refuses a second concurrent run), so one instance for each class
        is correct. ``aclose`` closes all of them when the run ends.
        """
        instances = HTTPClient._instances
        if cls not in instances:
            instances[cls] = cls(config)
        return instances[cls]

    def __getattr__(self, name: str) -> typing.Any:
        """Dynamically pass through methods on the http client"""
        return getattr(self.http_client, name)

    def add_header(self, key: str, value: str) -> None:
        """Add a default header to the http client"""
        self.http_client.headers.update({key: value})

    @classmethod
    def reset(cls) -> None:
        """Drop all instances without closing them (for tests)."""
        HTTPClient._instances.clear()

    @classmethod
    async def aclose(cls) -> None:
        """Close the HTTPX client of each instance and drop all instances.

        All subclasses share ``HTTPClient._instances``, so a call on any
        class closes them all. Drop all instances first, so a failed
        close does not leave a client for the next run. A failed close
        is logged and does not stop the other closes; it does not raise,
        so it cannot replace the result of the run.
        """
        instances = list(HTTPClient._instances.values())
        HTTPClient._instances.clear()
        for instance in instances:
            try:
                await instance.http_client.aclose()
            except Exception:
                LOGGER.exception('Failed to close %r', instance)


class BaseURLHTTPClient(HTTPClient):
    """Base client for APIs that use a common base URL.

    Subclasses should override the `_base_url` class variable to set the
    appropriate API endpoint. All HTTP method calls will automatically
    have the base URL prepended if not already absolute.
    """

    _base_url: str = broker.BASE_URL
    _http_methods = {
        'get',
        'post',
        'put',
        'delete',
        'patch',
        'head',
        'options',
    }

    @property
    def base_url(self) -> str:
        """Return the base URL"""
        return self._base_url

    def _prepend_base_url(self, url_or_path: str) -> str:
        """Prepend the base URL to the given URL if it's not absolute."""
        if url_or_path.startswith(('http://', 'https://', '//')):
            return url_or_path
        return f'{self.base_url.rstrip("/")}/{url_or_path.lstrip("/")}'

    async def _retry_on_rate_limit(
        self,
        method: typing.Callable,
        url: str,
        *args: typing.Any,
        max_retries: int = 3,
        base_delay: float = 1.0,
        idempotent: bool = True,
        **kwargs: typing.Any,
    ) -> httpx.Response:
        """Retry HTTP requests with exponential backoff on 429 errors.

        A request error is retried only when the request is idempotent or
        was not sent, so a timeout does not repeat a write.
        """
        for attempt in range(max_retries + 1):
            try:
                response = await method(url, *args, **kwargs)
                if response.status_code != HTTPStatus.TOO_MANY_REQUESTS:
                    return response

                if attempt == max_retries:
                    # Last attempt, return the response
                    return response

                # Calculate delay: base_delay * 2^attempt + jitter
                delay = base_delay * (2**attempt)

                # Check for Retry-After header
                retry_after = response.headers.get('retry-after')
                if (
                    retry_after
                    and (seconds := _retry_after(retry_after)) is not None
                ):
                    delay = max(delay, seconds)

                LOGGER.warning(
                    'Rate limited (429) on %s, retrying in %.1f seconds '
                    '(attempt %d/%d)',
                    utils.sanitize(url),
                    delay,
                    attempt + 1,
                    max_retries,
                )
                await asyncio.sleep(delay)

            except httpx.RequestError as exc:
                if attempt == max_retries or not (
                    idempotent or isinstance(exc, _NOT_SENT_ERRORS)
                ):
                    raise
                delay = base_delay * (2**attempt)
                LOGGER.warning(
                    'Request error on %s: %s, retrying in %.1f seconds '
                    '(attempt %d/%d)',
                    utils.sanitize(url),
                    exc,
                    delay,
                    attempt + 1,
                    max_retries,
                )
                await asyncio.sleep(delay)

        # This should never be reached, but helps with type checking
        raise RuntimeError('Retry logic failed unexpectedly')

    def __getattr__(self, name: str) -> typing.Any:
        """Override HTTP methods to prepend base URL when needed"""
        attr = getattr(self.http_client, name)
        if name in self._http_methods:

            async def wrapper(
                url: str, *args: typing.Any, **kwargs: typing.Any
            ) -> typing.Any:
                modified_url = self._prepend_base_url(url)
                LOGGER.debug('Using URL: %s', utils.sanitize(modified_url))
                return await self._retry_on_rate_limit(
                    attr,
                    modified_url,
                    *args,
                    idempotent=name.upper() not in NOT_IDEMPOTENT_METHODS,
                    **kwargs,
                )

            return wrapper
        return attr
