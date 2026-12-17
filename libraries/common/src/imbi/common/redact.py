"""Redaction of credential-shaped text before it is stored.

Defense in depth: a pattern list cannot know every secret format.
It catches the common ones before a response body or a log line
goes into a table that more people can read than the server log.
"""

import re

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


def scrub(text: str) -> str:
    """Return `text` with anything credential-shaped redacted."""
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


#: The known forms of a credential, for :func:`find_credential`.
_KNOWN_CREDENTIAL = re.compile(
    r'-----BEGIN [A-Z ]{0,40}PRIVATE KEY'
    r'|\bik_[A-Za-z0-9]{8,}'
    r'|(?<![\w-])eyJ[\w-]+\.[\w-]+\.[\w-]+'
    r'|\bgh[pousr]_[A-Za-z0-9]{36,255}'
    r'|\bgithub_pat_[A-Za-z0-9_]{22,255}'
    r'|\bglpat-[\w-]{20,}'
    r'|\bx(?:ox[a-z]|app)-[\w-]{10,}'
    r'|\bhooks\.slack\.com/services/\w+/\w+/\w+'
    r'|\b(?:AKIA|ASIA)[A-Z0-9]{16}\b'
    r'|\bAIza[\w-]{35}'
    r'|\bsk-(?:ant-|proj-)?[\w-]{20,}'
    r'|\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}'
    r'|\bnpm_[A-Za-z0-9]{36}'
    r'|\bpypi-[\w-]{50,}'
    r'|\bhvs\.[\w-]{20,}'
)
_URL_PASSWORD = re.compile(r'://[^/\s:@]{0,200}:([^@\s/]{1,500})@')
_AUTHORIZATION = re.compile(
    r'(?i)\b(?:bearer|basic)\s+(?=[\w\-.~+/=]{0,499}\d)([\w\-.~+/=]{16,500})'
)
#: A value that follows a name that ends with a credential word. The
#: value is quoted, or it is one word.
_ASSIGNED = re.compile(
    r"""(?ix)
    (?:password|passwd|passphrase|pwd|(?<=_)pass|secret|(?<!max_)token
       |credential
       |(?:api|access|private|secret|signing|encryption)[_ -]?key)
    (?:_(?:prod|production|staging|test|dev|old|new))?
    \d*[*_`"']{0,3}[ \t]*
    (?P<sign>[:=])[*_]{0,2}[ \t]*
    (?:(?P<quote>["'`])(?P<quoted>(?:(?!(?P=quote))[^\n]){1,500})(?P=quote)
       |(?P<word>[^\s"'`,;]+)(?=(?P<rest>[^\n]{0,200})))
    """
)
#: A value that stands for a credential and is not one: a variable, a
#: template, the name of a variable, a call, a URL, or a word.
_PLACEHOLDER = re.compile(
    r'(?i)[<{*\[(]|\$[{(]|\$[a-z_]+\W*$|(?-i:\$[A-Z_][A-Z0-9_]*\W*$)'
    r'|(?-i:[A-Z][A-Z0-9]*_[A-Z0-9_]+$)|[a-z_][\w.]*[(\[]|https?://'
    r'|secret://|x{3}|\.{3}|your[-_]'
    r'|(?:none|null|true|false|required|optional|redacted)\b'
)
#: A word or a short number, as in ``Token: 90 days``.
_PROSE = re.compile(r"(?:[A-Za-z][A-Za-z'-]*|\d{1,4})[.,;:!?)]*")


def _assigned(match: re.Match[str]) -> bool:
    """Whether the match gives a credential, and is not prose such as
    ``Token: ask the owner``."""
    value = match['quoted'] or match['word']
    if _PLACEHOLDER.match(value):
        return False
    if match['quoted'] or match['sign'] == '=':
        return True
    # After a colon, more words are prose, unless the first one does not
    # look like a word of it.
    return not match['rest'].strip(' \t.,;)*_') or not _PROSE.fullmatch(value)


def find_credential(text: str) -> str | None:
    """Return the first part of ``text`` that looks like a credential.

    It is for text that is refused when it has a credential, so it is
    stricter than :func:`scrub` about what is one: prose that only names
    a credential passes. It matches a known token prefix, a private key,
    and a value of any length that is assigned to a credential name.
    """
    if match := _KNOWN_CREDENTIAL.search(text):
        return match[0]
    for pattern in (_URL_PASSWORD, _AUTHORIZATION):
        for match in pattern.finditer(text):
            if not _PLACEHOLDER.match(match[1]):
                return match[0]
    for match in _ASSIGNED.finditer(text):
        if _assigned(match):
            return match[0].strip()
    return None
