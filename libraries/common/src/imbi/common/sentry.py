import contextlib
import logging
import os
from collections import abc
from typing import Any

import httpx

LOGGER = logging.getLogger(__name__)


def _is_tool_client_error(hint: Any) -> bool:
    """Return ``True`` for an MCP tool error caused by an HTTP 4xx.

    The Sentry MCP integration reports every tool error. When the API
    refuses a bad call with a 4xx, the model gets the error and can
    try again, so the event is not a bug (IMBI-3M).
    """
    error = ((hint or {}).get('exc_info') or (None, None, None))[1]
    # By name: fastmcp is an optional extra of this library.
    if type(error).__name__ != 'ToolError':
        return False
    while error is not None:
        if (
            isinstance(error, httpx.HTTPStatusError)
            and error.response.is_client_error
        ):
            return True
        error = error.__cause__
    return False


def _scrub(event: Any, hint: Any) -> Any:
    """Remove secrets from an error or transaction event.

    Drop the event when :func:`_is_tool_client_error` matches. Remove
    the query string of the request, and of each HTTP call in the
    breadcrumbs and spans: it can hold an OAuth code or an API key.
    """
    if _is_tool_client_error(hint):
        return None
    (event.get('request') or {}).pop('query_string', None)
    breadcrumbs = (event.get('breadcrumbs') or {}).get('values') or []
    for item in (*breadcrumbs, *(event.get('spans') or [])):
        (item.get('data') or {}).pop('http.query', None)
    return event


def _traces_sampler(sampling_context: dict[str, Any]) -> float:
    """Drop `/status` health-check transactions; sample everything else
    at `SENTRY_TRACES_SAMPLE_RATE` (default `0.0`).

    Matches `/status` and any prefixed variant (`/api/status`,
    `/assistant/status`, …) so health probes don't fill up Sentry quota.
    """
    asgi_scope = sampling_context.get('asgi_scope') or {}
    path = asgi_scope.get('path') or ''
    if path == '/status' or path.endswith('/status'):
        return 0.0
    raw_rate = os.environ.get('SENTRY_TRACES_SAMPLE_RATE', '0.0')
    try:
        return float(raw_rate)
    except ValueError:
        LOGGER.warning(
            'Invalid SENTRY_TRACES_SAMPLE_RATE=%r; defaulting to 0.0',
            raw_rate,
        )
        return 0.0


@contextlib.asynccontextmanager
async def sentry_lifespan() -> abc.AsyncIterator[None]:
    """Async lifespan hook that initializes Sentry inside the event loop.

    Per the Sentry Python docs, init() should be called inside an async
    function for async apps to ensure async code is instrumented properly.
    Add this as the first hook in your service's Lifespan() composition.
    """
    init()
    yield


def init(service_name: str | None = None) -> None:
    """Initialize Sentry SDK if SENTRY_DSN is configured.

    Reads SENTRY_DSN from the environment. No-ops if the variable is
    absent or sentry-sdk is not installed. FastAPI/Starlette integrations
    are added automatically when those packages are available.

    Performance tracing is opt-in: set SENTRY_TRACES_SAMPLE_RATE to a
    value > 0 (e.g. `0.1` for 10%) to enable it. Defaults to `0.0`.
    `/status` health-check requests (and any prefixed variant like
    `/api/status`) are always dropped from traces regardless of the
    sample rate.

    Args:
        service_name: Override the service name sent to Sentry. Defaults
            to the SERVICE environment variable (set per-container in
            compose.yml), falling back to 'unknown'.
    """
    try:
        import sentry_sdk
        import sentry_sdk.integrations
    except ImportError:  # pragma: no cover
        return

    dsn = os.environ.get('SENTRY_DSN')
    if not dsn:
        return

    name = service_name or os.environ.get('SERVICE', 'unknown')

    integrations: list[sentry_sdk.integrations.Integration] = []
    try:
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration

        integrations = [StarletteIntegration(), FastApiIntegration()]
    except ImportError:
        pass

    sentry_sdk.init(
        dsn=dsn,
        integrations=integrations,
        send_default_pii=False,
        server_name=name,
        traces_sampler=_traces_sampler,
        before_send=_scrub,
        before_send_transaction=_scrub,
        # No request body in any event: the secret routes take handles.
        max_request_body_size='never',
        # Locals can hold secrets under names that the SDK does not filter,
        # such as a password in a database URL.
        include_local_variables=False,
    )
    LOGGER.info('Sentry initialized for %s', name)
