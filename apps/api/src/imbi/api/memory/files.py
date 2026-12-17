"""The rules of memory files (ADR 0036): paths, the Open Knowledge Format
(OKF) 0.3, the trust of each line, and the index. No input or output."""

import datetime
import difflib
import json
import re
import typing
from collections import abc

import pydantic
import yaml

from imbi.common import redact

OKF_VERSION = '0.3'

#: Who wrote a line, from the lowest trust to the highest.
Trust = typing.Literal['external', 'agent', 'member', 'person']
TRUSTS: tuple[Trust, ...] = typing.get_args(Trust)

#: The folders that have one folder for each subject.
SUBJECTS = ('people', 'projects', 'teams', 'agents')
PREFERENCES = 'preferences.md'

type Line = tuple[str, str]

_MAX_PATH = 500
#: A technical limit, in characters: an edit compares all the lines.
_MAX_CONTENT = 256 * 1024
_SEGMENT = r"[A-Za-z0-9_@+-][A-Za-z0-9_@+.'-]*"
_FOLDER = re.compile(rf'(?:(?:org|{"|".join(SUBJECTS)})(?:/{_SEGMENT})*/?)?')
_RESERVED = ('index.md', 'log.md')
#: The keys that only Imbi writes.
_OWNED = ('generated', 'verified', 'x-imbi-trust')
_UNTIL = re.compile(r'\(until (\d{4}-\d{2}-\d{2})\)\s*$')


class Invalid(ValueError):
    """The path or the content breaks a rule of memory files."""


class Conflict(ValueError):
    """Later edits changed the lines of the revision to undo."""


class Meta(pydantic.BaseModel):
    """The frontmatter keys that Imbi reads. Other keys stay in the
    file."""

    type: str = pydantic.Field(min_length=1, max_length=100)
    description: str = pydantic.Field(
        min_length=1, max_length=500, pattern=r'^[^\r\n]+$'
    )
    title: str | None = pydantic.Field(
        default=None, max_length=200, pattern=r'^[^\r\n]*$'
    )
    tags: list[str] = []
    stale_after: datetime.datetime | None = None

    @pydantic.field_validator('type', 'description', 'title')
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        if value is not None and not (value := value.strip()):
            raise ValueError('the value is blank')
        return value

    @pydantic.field_validator('tags', mode='before')
    @classmethod
    def _one_tag(cls, value: object) -> object:
        return [value] if isinstance(value, str) else value or []

    @pydantic.field_validator('stale_after', mode='before')
    @classmethod
    def _no_number(cls, value: object) -> object:
        if isinstance(value, int | float):
            raise ValueError('use a date such as 2027-01-31')
        return value or None

    @pydantic.field_validator('stale_after')
    @classmethod
    def _utc(cls, value: datetime.datetime | None) -> datetime.datetime | None:
        """A date, and a time with no time zone, are in UTC."""
        if value is None or value.tzinfo:
            return value
        return value.replace(tzinfo=datetime.UTC)


def check_folder(folder: str) -> str:
    """Return the path of a folder: empty for the root, else with a
    slash at the end. It can be the path of a file too."""
    folder = folder.strip().lstrip('/')
    if folder.endswith('/index.md') or folder == 'index.md':
        folder = folder.removesuffix('index.md')
    if folder and not folder.endswith(('/', '.md')):
        folder += '/'
    if len(folder) > _MAX_PATH or not _FOLDER.fullmatch(folder):
        raise Invalid(
            f'{folder!r} is not a memory path. A path starts with people/, '
            'projects/, teams/, org/, or agents/'
        )
    return folder


def check_path(path: str) -> str:
    """Return the path of a file that a caller can write."""
    folder = check_folder(path)
    parts = folder.split('/')
    if len(parts) < (3 if parts[0] in SUBJECTS else 2) or not parts[-1]:
        raise Invalid(
            f'{path!r} is not the path of a memory file, such as '
            'projects/<slug>/releases.md'
        )
    # The subject can end with .md: an email of a .md domain.
    inner = parts[2:-1] if parts[0] in SUBJECTS else parts[1:-1]
    if any(part.endswith('.md') for part in inner):
        raise Invalid('The name of a folder cannot end with .md')
    if parts[-1] in _RESERVED:
        raise Invalid(f'Imbi makes {parts[-1]}: nobody can edit it')
    return folder


def contains(folders: abc.Iterable[str], path: str) -> bool:
    """Whether one of the folders, or of the files, is the path or has
    it."""
    return any(
        path.startswith(folder)
        if folder.endswith('/') or not folder
        else path == folder
        for folder in folders
    )


def subject_of(path: str) -> str:
    """Return the folder of the subject of a path."""
    parts = path.split('/')
    return '/'.join(parts[: 2 if parts[0] in SUBJECTS else 1]) + '/'


def is_preferences(path: str) -> bool:
    parts = path.split('/')
    return len(parts) == 3 and parts[0] == 'people' and parts[2] == PREFERENCES


def check_author(path: str, trust: str, kind: str) -> None:
    """Only the words of a person go to their preferences. Imbi itself
    (``system``) can remove lines."""
    if is_preferences(path) and trust != 'person' and kind != 'system':
        raise Invalid('Only that person can edit their preferences')


def _without_owned(head: list[str]) -> list[str]:
    """Drop the keys that only Imbi writes, with their values."""
    kept: list[str] = []
    drop = False
    for line in head:
        if line[:1] not in (' ', '\t', '-', ''):
            drop = line.partition(':')[0].strip('\'" ') in _OWNED
        if not drop:
            kept.append(line)
    return kept


class _NoAliases(yaml.SafeLoader):
    """A safe loader that refuses aliases. An alias can expand to a
    very large value, or make a cycle."""

    def compose_node(
        self, parent: typing.Any, index: typing.Any
    ) -> typing.Any:
        if self.check_event(yaml.AliasEvent):
            raise Invalid('The frontmatter cannot use YAML aliases')
        return super().compose_node(parent, index)

    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[typing.Any, typing.Any]:
        # A duplicate key hides the first value from the credential
        # scan. The parent merges the << keys into node.value first.
        mapping = super().construct_mapping(node, deep=deep)
        if len(mapping) != len(node.value):
            raise Invalid('The frontmatter has a duplicate key')
        return mapping


def _pairs(value: typing.Any) -> typing.Any:
    """Return the value with each mapping as a list of mappings with one
    key each. JSON cannot use a key such as a date, and two keys can
    have the same text. The JSON keeps ``"key": value``, which the
    credential scan finds."""
    if isinstance(value, dict):
        return [{str(k): _pairs(v)} for k, v in value.items()]  # pyright: ignore[reportUnknownVariableType,reportUnknownArgumentType]
    if isinstance(value, list):
        return [_pairs(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
    return value


def parse(content: str) -> tuple[str, Meta]:
    """Return the content as Imbi stores it, and its frontmatter.

    Raises:
        Invalid: The frontmatter is not valid, or the content has text
            that looks like a credential.

    """
    if '\x00' in content:
        raise Invalid('The content has a NUL character')
    if len(content) > _MAX_CONTENT:
        raise Invalid(f'The content has more than {_MAX_CONTENT} characters')
    lines = content.replace('\r\n', '\n').rstrip('\n').split('\n')
    if lines[0] != '---' or '---' not in lines[1:]:
        raise Invalid(
            'A memory file starts with YAML frontmatter between two --- '
            'lines, with a type and a description'
        )
    end = lines.index('---', 1)
    head = _without_owned(lines[1:end])
    try:
        values: dict[str, typing.Any] = yaml.load(
            '\n'.join(head),
            Loader=_NoAliases,  # noqa: S506 - a SafeLoader
        )
    except Invalid:
        raise
    except (yaml.YAMLError, ValueError, RecursionError) as err:
        # A date that does not exist is a ValueError.
        raise Invalid(f'The frontmatter is not valid YAML: {err}') from err
    try:
        if not isinstance(values, dict):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise Invalid('The frontmatter is not a YAML mapping')
        if owned := [key for key in _OWNED if key in values]:
            raise Invalid(f'Only Imbi can set {owned[0]}')
        meta = Meta.model_validate(values)
    except pydantic.ValidationError as err:
        raise Invalid(
            'The frontmatter is not valid: '
            + '; '.join(
                f'{".".join(map(str, e["loc"]))}: {e["msg"]}'
                for e in err.errors()
            )
        ) from err
    if '\\u0000' in meta.model_dump_json():
        raise Invalid('The frontmatter has a NUL character')
    content = '\n'.join(['---', *head, *lines[end:]]) + '\n'
    # The decoded frontmatter too, with the keys that Meta does not
    # read: YAML escapes can hide a credential.
    if found := redact.find_credential(content) or redact.find_credential(
        json.dumps(_pairs(values), default=str, ensure_ascii=False)
    ):
        raise Invalid(
            f'{found!r} looks like a credential, so nothing was saved. Do '
            'not write secrets to memory. If it is not a secret, write it '
            'in a different way'
        )
    return content, meta


def lines_of(content: str | None) -> list[str]:
    """The lines of stored content."""
    return content.removesuffix('\n').split('\n') if content else []


def trust_lines(
    old: list[str], old_trust: list[str], new: list[str], trust: str
) -> list[str]:
    """Return the trust of each line of ``new``. A line that did not
    change keeps its trust. When an agent writes over an external line,
    or moves it, the result stays external."""
    outside = {
        line.strip()
        for line, was in zip(old, old_trust, strict=True)
        if trust == 'agent' and was == 'external'
    } - {''}
    changes = difflib.SequenceMatcher(None, old, new).get_opcodes()
    # An agent can move external text and change it in the same edit,
    # so when it removes external text, each line that it adds is
    # external.
    over = trust == 'agent' and any(
        'external' in old_trust[i1:i2]
        for tag, i1, i2, _, _ in changes
        if tag != 'equal'
    )
    result: list[str] = []
    for tag, i1, i2, j1, j2 in changes:
        if tag == 'equal':
            result += old_trust[i1:i2]
        else:
            result += [
                'external' if over or line.strip() in outside else trust
                for line in new[j1:j2]
            ]
    return result


def lowest(trusts: abc.Iterable[str]) -> str:
    """The trust of a file is the lowest trust of its lines."""
    found = set(trusts)
    return next((t for t in TRUSTS if t in found), TRUSTS[0])


def undo(
    before: list[Line], after: list[Line], current: list[Line]
) -> list[Line]:
    """Return ``current`` without the change from ``before`` to
    ``after``.

    Raises:
        Conflict: A later edit changed the same lines.

    """
    if [text for text, _ in after] == [text for text, _ in current]:
        return before
    if not before or not after or not current:
        # A create or a delete, with a later edit.
        raise Conflict
    texts = [text for text, _ in after]
    change = difflib.SequenceMatcher(None, texts, [text for text, _ in before])
    later = difflib.SequenceMatcher(None, texts, [text for text, _ in current])
    blocks = later.get_matching_blocks()
    result: list[Line] = []
    at = 0
    for tag, i1, i2, j1, j2 in change.get_opcodes():
        if tag == 'equal':
            continue
        # The lines, and one line around them, must be as the edit left
        # them. The place comes from the later edits, so the same text in
        # another section does not count.
        low, high = max(i1 - 1, 0), min(i2 + 1, len(after))
        offset = next(
            (
                block.b - block.a
                for block in blocks
                if block.a <= low and high <= block.a + block.size
            ),
            None,
        )
        if offset is None:
            raise Conflict
        result += current[at : i1 + offset] + before[j1:j2]
        at = i2 + offset
    return result + current[at:]


def unexpired(content: str, now: datetime.datetime) -> str:
    """Return the content without the lines whose ``(until <date>)`` has
    passed in every time zone."""
    today = (now - datetime.timedelta(hours=12)).date().isoformat()
    lines = content.split('\n')
    body = lines.index('---', 1)
    return '\n'.join(
        line
        for at, line in enumerate(lines)
        if at <= body
        or not (match := _UNTIL.search(line))
        or match[1] >= today
    )


def title(path: str, meta: dict[str, typing.Any]) -> str:
    name = path.rsplit('/', 1)[-1].removesuffix('.md').replace('-', ' ')
    return meta.get('title') or name[:1].upper() + name[1:]


def search_text(path: str, content: str, meta: dict[str, typing.Any]) -> str:
    """Return the title, the description, and the tags in place of the
    frontmatter, then the body."""
    lines = content.split('\n')
    body = '\n'.join(lines[lines.index('---', 1) + 1 :])
    head = [title(path, meta), meta['description'], *meta.get('tags', [])]
    return '\n'.join([*head, body])


def is_stale(meta: dict[str, typing.Any], now: datetime.datetime) -> bool:
    value: str | None = meta.get('stale_after')
    return value is not None and datetime.datetime.fromisoformat(value) <= now


def index(
    folder: str,
    found: abc.Iterable[tuple[str, dict[str, typing.Any], str]],
    now: datetime.datetime,
) -> str:
    """Return the ``index.md`` of a folder, from the ``(path, meta,
    trust)`` of each file in it."""
    lines: list[str] = []
    for path, meta, trust in found:
        notes = [
            *(['stale: check it before use'] if is_stale(meta, now) else []),
            *(['has text from outside Imbi'] if trust == TRUSTS[0] else []),
        ]
        lines.append(
            f'* [{title(path, meta)}]({path.removeprefix(folder)})'
            f' - {meta["description"]}'
            + (f' ({"; ".join(notes)})' if notes else '')
        )
    return '\n'.join([f'# {folder.rstrip("/") or "Memory"}', '', *lines]) + (
        '\n'
    )


def export(content: str, trust: str, actor: str, at: datetime.datetime) -> str:
    """Return the content with the keys that Imbi owns."""
    lines = content.split('\n')
    end = lines.index('---', 1)
    owned = yaml.safe_dump(  # pyright: ignore[reportUnknownMemberType]
        {
            'generated': {'by': actor, 'at': at.isoformat()},
            'x-imbi-trust': trust,
        },
        sort_keys=False,
    ).rstrip('\n')
    return '\n'.join([*lines[:end], owned, *lines[end:]])
