"""Redaction of credential-shaped text before it is stored.

Defense in depth: a pattern list cannot know every secret format.
It catches the common ones before a response body or a log line
goes into a table that more people can read than the server log.
"""

import re
import typing

_REDACTED = '[redacted]'

#: Patterns for material that must never be persisted, each with the
#: replacement that keeps enough context to read a log without the secret.
#: Ordered most specific first so a bearer header is redacted whole rather
#: than leaving the scheme behind.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r'(?i)\b(bearer|basic)\s+[\w\-.~+/=]+'),
        rf'\1 {_REDACTED}',
    ),
    # GitHub's `Authorization: token <value>` scheme. The value must be
    # long, so prose such as "token expired" stays readable.
    (
        re.compile(r'(?i)\b(token)\s+[\w\-.~+/=]{20,}'),
        rf'\1 {_REDACTED}',
    ),
    (re.compile(r'\bik_[A-Za-z0-9]{8,}'), _REDACTED),
    (re.compile(r'\beyJ[\w-]+\.[\w-]+\.[\w-]+'), _REDACTED),
    (
        re.compile(
            r'\b(?:gh[pousr]_[A-Za-z0-9]{36,255}'
            r'|github_pat_[A-Za-z0-9_]{22,255})'
        ),
        _REDACTED,
    ),
    # A URL can carry a credential in its query string or its userinfo,
    # and a log line that names a failed request often holds the URL.
    (
        re.compile(
            r'(?i)([?&][\w-]*(?:password|secret|token|api_key)[\w-]*=)'
            r'[^&\s]+'
        ),
        rf'\1{_REDACTED}',
    ),
    (re.compile(r'(://[^/\s:@]+:)[^@\s/]+@'), rf'\1{_REDACTED}@'),
    # The keyword may sit anywhere in the key rather than be the whole of it:
    # `access_token` and `refresh_token` are every bit as sensitive as
    # `token`, and requiring an exact match let them through into
    # `response_excerpt`. `client_secret` needs no separate alternative now
    # that `secret` matches as a substring. Deliberately over-broad —
    # redacting a `token_type` costs a log reader nothing, while missing an
    # access token costs a credential. Single quotes cover a Python dict
    # repr, which is how a payload usually reaches a log line. The value
    # consumes backslash escapes, so an escaped quote does not end it early
    # and leave the rest of the secret behind.
    (
        re.compile(
            r"""(?i)(["'])([\w-]*(?:password|secret|token|api_key)[\w-]*)\1"""
            r"""\s*:\s*(["'])(?:\\.|(?!\3)[^\\])*\3"""
        ),
        rf'\1\2\1: \3{_REDACTED}\3',
    ),
)


_CREDENTIAL_KEY = re.compile(
    r'(?i)password|secret|token|api_?key|private_?key|credential'
)


def is_credential_key(name: str) -> bool:
    """Whether a field or key named `name` holds a credential."""
    return _CREDENTIAL_KEY.search(name) is not None


def credential_values(value: object) -> object:
    """Return `value` with the value under each credential key redacted.

    Walks nested dicts and lists, so a request body echoed in an error
    keeps its shape without the secrets in it.
    """
    if isinstance(value, dict):
        mapping = typing.cast('dict[object, object]', value)
        return {
            key: _REDACTED
            if isinstance(key, str) and is_credential_key(key)
            else credential_values(item)
            for key, item in mapping.items()
        }
    if isinstance(value, list):
        items = typing.cast('list[object]', value)
        return [credential_values(item) for item in items]
    return value


def scrub(text: str) -> str:
    """Return `text` with anything credential-shaped redacted."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text
