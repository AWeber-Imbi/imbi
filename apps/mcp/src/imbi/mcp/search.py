"""Tool search for code mode.

BM25 over three fields of each tool: the name, the tags, and the
description with the parameter names. A match in the name counts
most. Words are reduced to a stem, and verbs to a few groups, so
``policies`` finds ``list_policies`` and ``add`` finds ``create_*``.
"""

import collections
import itertools
import math
import re
import typing
import unicodedata

if typing.TYPE_CHECKING:
    from collections import abc

    from fastmcp import tools as fastmcp_tools

_MIN_STEM = 3
_MIN_WORD = 2

_WEIGHTS = {'name': 3.0, 'tags': 1.5, 'text': 1.0}
_K1 = 1.2
_B = {'name': 0.5, 'tags': 0.3, 'text': 0.75}

_STOP = frozenset(
    [
        'a',
        'an',
        'and',
        'are',
        'am',
        'as',
        'at',
        'be',
        'by',
        'do',
        'does',
        'for',
        'from',
        'how',
        'i',
        'in',
        'into',
        'is',
        'it',
        'its',
        'me',
        'my',
        'of',
        'on',
        'or',
        'our',
        'than',
        'that',
        'the',
        'their',
        'there',
        'this',
        'to',
        'was',
        'what',
        'which',
        'who',
        'with',
    ]
)

_VERBS = {
    'add': 'create',
    'create': 'create',
    'make': 'create',
    'new': 'create',
    'record': 'create',
    'register': 'create',
    'write': 'create',
    'delete': 'delete',
    'remove': 'delete',
    'change': 'update',
    'edit': 'update',
    'modify': 'update',
    'patch': 'update',
    'put': 'update',
    'set': 'update',
    'update': 'update',
    'fetch': 'get',
    'find': 'get',
    'get': 'get',
    'read': 'get',
    'all': 'list',
    'list': 'list',
}

_ALIASES = {
    'am': ('current', 'me'),
    'i': ('current', 'me'),
    'me': ('current', 'me'),
    'my': ('current', 'me'),
    'many': ('count',),
    'number': ('count',),
    'deploy': ('deployment',),
    'start': ('run', 'start'),
    'block': ('blocker',),
    'blocks': ('blocker',),
}


_SIBILANT = ('ss', 'us', 'x', 'zz', 'ch', 'sh')
_NOT_PLURAL = ('ss', 'us', 'is')
_MAX_QUERY_WORDS = 32


def _plural(word: str) -> bool:
    return (
        word.endswith('s')
        and not word.endswith(_NOT_PLURAL)
        and len(word) > _MIN_STEM
    )


def _stem(word: str) -> str:
    if word.endswith('ies') and len(word) - 3 >= _MIN_STEM:
        return word[:-3] + 'y'
    if word.endswith('es') and word[:-2].endswith(_SIBILANT):
        word = word[:-2]
    elif _plural(word):
        word = word[:-1]
    else:
        for suffix in ('ing', 'ed'):
            if word.endswith(suffix) and len(word) - len(suffix) >= _MIN_STEM:
                word = word[: -len(suffix)]
                break
    if word.endswith('e') and len(word) > _MIN_STEM:
        word = word[:-1]
    return word


def _words(text: str) -> list[str]:
    text = unicodedata.normalize('NFKC', text).casefold()
    return re.findall(r'[^\W_]+', text)


def _pairs(words: list[str]) -> list[str]:
    return [f'{a} {b}' for a, b in itertools.pairwise(words)]


def _document_terms(text: str) -> list[str]:
    words = [word for word in _words(text) if len(word) >= _MIN_WORD]
    out = [_stem(word) for word in words]
    out.extend(
        _stem(_VERBS[word])
        for word in words
        if word in _VERBS and _VERBS[word] != word
    )
    return out


def _query_terms(query: str) -> list[str]:
    """Return the terms of a query: the stems of its words, each verb's
    group, the aliases of its words, ``list`` for a plural, and the
    pairs of adjacent words, with and without the verb groups."""
    out: list[str] = []
    plain: list[str] = []
    grouped: list[str] = []
    for word in _words(query)[:_MAX_QUERY_WORDS]:
        out.extend(_ALIASES.get(word, ()))
        if word in _STOP or len(word) < _MIN_WORD:
            continue
        stem = _stem(word)
        group = _stem(_VERBS.get(word, word))
        out.append(stem)
        if group != stem:
            out.append(group)
        if _plural(word) and stem != word:
            out.append('list')
        plain.append(stem)
        grouped.append(group)
    if not out:
        return []
    return out + _pairs(plain) + _pairs(grouped)


def _fields(tool: fastmcp_tools.Tool) -> dict[str, list[str]]:
    text = [tool.description or '']
    properties: object = (tool.parameters or {}).get('properties')
    if isinstance(properties, dict):
        text.extend(map(str, typing.cast('dict[str, object]', properties)))
    name = [_stem(word) for word in _words(tool.name)]
    return {
        'name': _document_terms(tool.name) + _pairs(name),
        'tags': _document_terms(' '.join(sorted(tool.tags or ()))),
        'text': _document_terms(' '.join(text)),
    }


class Index:
    """A BM25F index of a tool catalog."""

    def __init__(self, tools: abc.Sequence[fastmcp_tools.Tool]) -> None:
        self.tools = list(tools)
        self._fields = [_fields(tool) for tool in self.tools]
        self._counts = [
            {
                field: collections.Counter(words)
                for field, words in fields.items()
            }
            for fields in self._fields
        ]
        n = len(self.tools) or 1
        self._average = {
            field: sum(len(fields[field]) for fields in self._fields) / n
            or 1.0
            for field in _WEIGHTS
        }
        frequency: collections.Counter[str] = collections.Counter()
        for fields in self._fields:
            frequency.update({w for words in fields.values() for w in words})
        self._idf = {
            word: math.log(1 + (n - df + 0.5) / (df + 0.5))
            for word, df in frequency.items()
        }

    def _score(self, i: int, query: list[str]) -> float:
        score = 0.0
        for word in set(query):
            idf = self._idf.get(word)
            if idf is None:
                continue
            weight = 0.0
            for field, factor in _WEIGHTS.items():
                tf = self._counts[i][field][word]
                if tf:
                    length = len(self._fields[i][field]) / self._average[field]
                    weight += (
                        factor * tf / (1 - _B[field] + _B[field] * length)
                    )
            score += idf * weight * (_K1 + 1) / (weight + _K1)
        return score

    def search(self, query: str) -> list[fastmcp_tools.Tool]:
        """Return the tools that match the query, best first."""
        words = _query_terms(query)
        if not words:
            return []
        scored = [(self._score(i, words), i) for i in range(len(self.tools))]
        ranked = sorted(
            ((score, i) for score, i in scored if score > 0),
            key=lambda pair: -pair[0],
        )
        return [self.tools[i] for _, i in ranked]


async def search(
    tools: abc.Sequence[fastmcp_tools.Tool], query: str
) -> abc.Sequence[fastmcp_tools.Tool]:
    """Rank the tools for the query."""
    return Index(tools).search(query)
