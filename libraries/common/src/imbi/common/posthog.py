"""Optional PostHog telemetry for Imbi's own services.

Everything here is a no-op until ``POSTHOG_API_KEY`` is set. The module
configures the global ``posthog`` client, so the ASGI middleware, the
MCP analytics instrumentation, and the AI observability wrapper all
send through one client, which flushes when the process exits.

Environment variables:

- ``POSTHOG_API_KEY``: the project key. Unset turns off every signal.
- ``POSTHOG_HOST``: the ingestion host (default ``DEFAULT_HOST``).
- ``POSTHOG_ERROR_TRACKING``: send exceptions (default ``true``).
- ``POSTHOG_MCP_ANALYTICS``: ``imbi-mcp`` tool calls (default ``false``).
- ``POSTHOG_AI_OBSERVABILITY``: ``imbi-assistant`` and ``imbi-slackbot``
  LLM calls, and ``imbi-api`` generative prompt runs (default
  ``false``).
- ``POSTHOG_AI_PRIVACY_MODE``: leave prompt and output text out of AI
  events (default ``true``).
"""

import hashlib
import logging
import os
import re
import typing

LOGGER = logging.getLogger(__name__)

DEFAULT_HOST = 'https://us.i.posthog.com'

#: Event properties never sent: the client IP address, and the MCP tool
#: arguments and results, which can hold project data or secrets.
_DROPPED_PROPERTIES = (
    '$ip',
    '$mcp_parameters',
    '$mcp_response',
)

#: Free text that is kept, after ``_TEXT_REDACTIONS``: the agent-written
#: intent, and the tool error text so failures can be diagnosed.
_REDACTED_PROPERTIES = ('$mcp_intent', '$mcp_error_message')

#: The SDK error-message limit; it also bounds the redaction regex time.
_MAX_REDACTED_LENGTH = 2048

#: A path segment that holds an email, such as ``/users/{email}``.
_EMAIL_SEGMENT = re.compile(r'[^/?#]*(?:@|%40)[^/?#]*', re.IGNORECASE)

#: A credential key, such as ``api_key`` or ``"password"``.
_CREDENTIAL_KEY = r'[\w-]*(?:password|passwd|secret|token|api[_-]?key)\w*'

#: A backslash escape in a quoted value. An escaped quote that is
#: followed by a credential key is not an escape: the backslash is
#: literal, and the quote closes the value, so the next credential is
#: redacted separately.
_ESCAPE = r'\\(?!["\']\W*(?i:' + _CREDENTIAL_KEY + r')["\']?\s*[:=])[\s\S]'

#: The start of the next credential assignment. A quoted value with
#: escapes does not continue past it, so the next credential is
#: redacted separately.
_NEXT_KEY = r'\s*\b(?i:' + _CREDENTIAL_KEY + r')["\']?\s*[:=]'

#: The body of a quoted value with escapes, for each quote style.
_DOUBLE_BODY = r'(?:(?!' + _NEXT_KEY + r')(?:' + _ESCAPE + r'|[^"\\]))*'
_SINGLE_BODY = r'(?:(?!' + _NEXT_KEY + r')(?:' + _ESCAPE + r'|[^\'\\]))*'

#: A quoted value with escapes that ends at its closing quote, at the
#: next credential key, or at the end of truncated text (which can cut
#: an escape after its backslash), then the same values without escapes.
_QUOTED = (
    r'"' + _DOUBLE_BODY + r'(?:"|(?=' + _NEXT_KEY + r')|\\?$)'
    r'|\'' + _SINGLE_BODY + r'(?:\'|(?=' + _NEXT_KEY + r')|\\?$)'
    r'|"[^"]*"|\'[^\']*\'|"[^"]*$|\'[^\']*$'
)

#: Text the SDK does not redact in ``_REDACTED_PROPERTIES``: short
#: credentials and bare phone numbers or IDs. A credential key can be
#: quoted, as in JSON, and a quoted value is redacted completely.
_TEXT_REDACTIONS = (
    (
        re.compile(
            r'\b((?i:bearer|authorization["\']?\s*:\s*["\']?(?:basic|token))'
            r'|Basic)\s+(?:' + _QUOTED + r'|[^\s"\']+)'
        ),
        r'\1 [redacted]',
    ),
    (
        re.compile(
            r'\b(' + _CREDENTIAL_KEY + r'["\']?)(\s*[:=]\s*)'
            r'(?:' + _QUOTED + r'|\S+)',
            re.IGNORECASE,
        ),
        r'\1\2[redacted]',
    ),
    (re.compile(r'\d{7,}'), '[number]'),
)

_started = False


def _flag(value: str | None, default: bool) -> bool:
    value = (value or '').strip().lower()
    if not value:
        return default
    return value in {'1', 'true', 'yes', 'on'}


def enabled() -> bool:
    """Return ``True`` when ``POSTHOG_API_KEY`` is set."""
    return bool(os.environ.get('POSTHOG_API_KEY', '').strip())


def error_tracking() -> bool:
    return enabled() and _flag(os.environ.get('POSTHOG_ERROR_TRACKING'), True)


def mcp_analytics() -> bool:
    return enabled() and _flag(os.environ.get('POSTHOG_MCP_ANALYTICS'), False)


def ai_observability() -> bool:
    return enabled() and _flag(
        os.environ.get('POSTHOG_AI_OBSERVABILITY'), False
    )


def distinct_id(subject: str) -> str:
    """Return the PostHog ``distinct_id`` for a token subject.

    A user's token subject is their email, which must not reach
    PostHog. The UI uses the same SHA-256 hex digest, so one person has
    one id in every app. The id is pseudonymous: whoever knows an email
    can compute its id.
    """
    return hashlib.sha256(subject.strip().lower().encode()).hexdigest()


def _scrub(message: dict[str, typing.Any]) -> dict[str, typing.Any]:
    properties = message.get('properties') or {}
    for name in _DROPPED_PROPERTIES:
        properties.pop(name, None)
    # Routes such as /users/{email} put an email in the request path.
    for name in ('$request_path', '$current_url'):
        value = properties.get(name)
        if isinstance(value, str):
            properties[name] = _EMAIL_SEGMENT.sub('[email]', value)
    for name in _REDACTED_PROPERTIES:
        text = properties.get(name)
        if isinstance(text, str):
            text = text[:_MAX_REDACTED_LENGTH]
            for pattern, replacement in _TEXT_REDACTIONS:
                text = pattern.sub(replacement, text)
            properties[name] = text
    return message


def init() -> bool:
    """Configure the global PostHog client from the environment.

    Returns ``False`` (and changes nothing) when the key is not set or
    the ``posthog`` package is not installed. Safe to call twice.
    """
    global _started
    if _started:
        return True
    if not enabled():
        return False
    try:
        import posthog
    except ImportError:  # pragma: no cover
        return False
    posthog.api_key = os.environ['POSTHOG_API_KEY'].strip()
    posthog.host = os.environ.get('POSTHOG_HOST') or DEFAULT_HOST
    posthog.enable_exception_autocapture = error_tracking()
    # Frame locals can hold secret handles (ADR 0022); never send them.
    posthog.capture_exception_code_variables = False
    posthog.privacy_mode = _flag(
        os.environ.get('POSTHOG_AI_PRIVACY_MODE'), True
    )
    posthog.super_properties = {
        'service': os.environ.get('SERVICE', 'unknown')
    }
    posthog.before_send = _scrub
    posthog.default_client = None  # replace any client made before now
    posthog.setup()
    _started = True
    LOGGER.info('PostHog initialized')
    return True


def middleware() -> list[typing.Any]:
    """Start PostHog and return its exception middleware, if any.

    The middleware sends the method, path, user agent, and the URL
    without its query string; never a body, cookies, or headers.
    """
    if not (init() and error_tracking()):
        return []
    from posthog.integrations import asgi
    from starlette.middleware import Middleware

    return [
        Middleware(asgi.PosthogASGIMiddleware, capture_tracing_headers=False)
    ]


def install(app: typing.Any) -> None:
    """Add :func:`middleware` to ``app``.

    Call from the app factory: middleware cannot be added once the app
    has started.
    """
    for item in middleware():
        app.add_middleware(item.cls, *item.args, **item.kwargs)


def capture_exception(exc: BaseException) -> None:
    """Send a handled exception, when error tracking is on."""
    if not (init() and error_tracking()):
        return
    import posthog

    posthog.capture_exception(exc)
