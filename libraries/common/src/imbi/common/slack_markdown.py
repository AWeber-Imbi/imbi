"""Escape values from users for Slack message text.

It has no imports from Imbi, so the render worker
(:mod:`imbi.common.prompts.rendering`) can use it.
"""

import re

_CHARS = r'[\\`*_~\[\]()#|]'
_MARKDOWN = re.compile(f'({_CHARS})')
_ESCAPED = re.compile(rf'\\({_CHARS})')


def escape(value: str) -> str:
    """Escape ``value`` for the Markdown text of a post, so that a value
    from a user, such as a ticket title, shows as plain text: not as a
    link, a heading, a quote, or a mention (issue #1613). ``&``, ``<``,
    and ``>`` become entities, and each Markdown character gets a
    backslash."""
    return _MARKDOWN.sub(r'\\\1', escape_entities(value))


def escape_entities(value: str) -> str:
    """Escape only ``&``, ``<``, and ``>``: the value keeps its Markdown,
    but cannot add a mention or a ``<url|text>`` link."""
    return (
        value.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')
    )


def unescape(value: str) -> str:
    """Remove the backslashes that :func:`escape` added, for example
    from an email in a mention, ``<@a\\_b@example.com>``."""
    return _ESCAPED.sub(r'\1', value)
