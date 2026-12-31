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

#: Text the SDK does not redact in ``_REDACTED_PROPERTIES``: short
#: credentials and bare phone numbers or IDs. All text after the first
#: auth keyword or credential key is redacted, to the end of the text.
#: Values are not parsed, because each line-based or quote-based rule
#: leaked a different case: a newline, an escape, a cut quote or a later
#: key can end a value early. The cost: the text after the key is not
#: sent. Both rules end at the end of the text, so the earliest key wins
#: in either order.
_TEXT_REDACTIONS = (
    (
        # Bare ``Basic`` is case-sensitive, so "Find basic facts" is kept.
        re.compile(
            r'\b((?i:bearer(?![\w-])(?!["\']?\s*[:=])'
            r'|authorization["\']?\s*[:=])|Basic(?=\s))[\s\S]*'
        ),
        r'\1 [redacted]',
    ),
    (
        re.compile(
            r'\b([\w-]*(?:password|passwd|secret|token|api[_-]?key|bearer)\w*'
            r'["\']?\s*[:=])[\s\S]*',
            re.IGNORECASE,
        ),
        r'\1 [redacted]',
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
    # The module declares these as None or False, so set them by name.
    vars(posthog).update(
        api_key=os.environ['POSTHOG_API_KEY'].strip(),
        host=os.environ.get('POSTHOG_HOST') or DEFAULT_HOST,
        enable_exception_autocapture=error_tracking(),
        # Frame locals can hold secret handles (ADR 0022); never send them.
        capture_exception_code_variables=False,
        privacy_mode=_flag(os.environ.get('POSTHOG_AI_PRIVACY_MODE'), True),
        super_properties={'service': os.environ.get('SERVICE', 'unknown')},
        before_send=_scrub,
        default_client=None,  # replace any client made before now
    )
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
