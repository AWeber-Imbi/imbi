"""The commands of agent memory (ADR 0036): what an agent or a workflow
does with the files, inside the folders that it can use."""

import dataclasses
import typing

import pydantic

from imbi.api import memory
from imbi.api.memory import files, subjects
from imbi.common import graph

_SEARCH_LIMIT = 8


class Command(pydantic.BaseModel):
    """One call of the ``memory`` tool."""

    command: typing.Literal[
        'view', 'create', 'str_replace', 'insert', 'delete', 'search'
    ]
    path: str = pydantic.Field(default='', max_length=600)
    #: ``create``
    file_text: str | None = None
    #: ``str_replace``
    old_str: str | None = None
    new_str: str | None = None
    #: ``insert``
    insert_line: int | None = pydantic.Field(default=None, ge=0)
    insert_text: str | None = None
    #: ``search``
    query: str | None = pydantic.Field(default=None, max_length=2000)
    #: The version and the id of the file that the agent saw last. The
    #: harness adds them, not the model.
    version: int | None = None
    file_id: str | None = None


class Result(pydantic.BaseModel):
    """What the tool gives the model."""

    text: str
    error: bool = False
    #: The file now. ``version`` and ``file_id`` are ``None`` after a
    #: delete, and when the command was not about one file.
    path: str | None = None
    version: int | None = None
    file_id: str | None = None


@dataclasses.dataclass(frozen=True)
class Access:
    """What the writer can do. The folders are stored ones, with the id
    of the subject."""

    org_id: str
    author: memory.Author
    read: tuple[str, ...]
    write: tuple[str, ...]
    #: The person whose words the writer has now, when they can be the
    #: preferences of that person.
    speaker: str | None = None


async def run(db: graph.Graph, access: Access, command: Command) -> Result:
    """Run a command of the ``memory`` tool. An error is a result that
    tells the model what to change."""
    try:
        return await _COMMANDS[command.command](db, access, command)
    except memory.Stale as err:
        text = (
            'There is no such file. Use create.'
            if err.args == (None,)
            else 'The file exists, or it changed after you viewed it. View'
            ' it, then edit it.'
        )
        return Result(text=text, error=True)
    except files.Invalid as err:
        return Result(text=str(err), error=True)


async def _readable(db: graph.Graph, access: Access, path: str) -> list[str]:
    """Return the stored folders to read for a path: the path itself, or
    the folders in it that the agent can read."""
    stored, _ = await subjects.resolve(
        db, access.org_id, files.check_folder(path)
    )
    if files.contains(access.read, stored):
        return [stored]
    if stored.endswith('.md'):
        # A file is not a folder: a folder that starts with its path,
        # such as ``org/a.md-old/``, does not let the agent read it.
        raise files.Invalid(f'You cannot read {path}')
    inside = [folder for folder in access.read if folder.startswith(stored)]
    if not inside:
        raise files.Invalid(f'You cannot read {path}')
    return inside


async def _writable(
    db: graph.Graph, access: Access, path: str
) -> tuple[memory.Author, str]:
    """Return the author of an edit of the file, and the path to edit:
    the one that was checked, with the id of its subject, so that a
    rename after the check cannot change the file.

    Raises:
        files.Invalid: The agent cannot edit it.

    """
    path = files.check_path(path)
    if files.is_preferences(path):
        if access.speaker != path.split('/')[1]:
            raise files.Invalid(
                'Only the words of that person in the current turn can go'
                ' to their preferences.md'
            )
        return access.author._replace(trust='person'), path
    stored, _ = await subjects.resolve(db, access.org_id, path)
    if not files.contains(access.write, stored):
        raise files.Invalid(f'You cannot write to {path}')
    return access.author, stored


async def _view(db: graph.Graph, access: Access, command: Command) -> Result:
    folders = await _readable(db, access, command.path)
    path = files.check_folder(command.path)
    if not path.endswith('.md'):
        rows = await memory.listing(db, access.org_id, folders, by_id=True)
        return Result(text=memory.index('', rows))
    # The checked path, with the id: a rename after the check cannot
    # change the file.
    row = await memory.read(db, access.org_id, folders[0], by_id=True)
    if row is None:
        raise files.Invalid(f'There is no file {path}')
    trust: list[str] = row['line_trust']
    lines = [
        f'{n:>6}\t{"[outside Imbi] " if t == "external" else ""}{line}'
        for n, (line, t) in enumerate(
            zip(files.lines_of(row['content']), trust, strict=True), 1
        )
    ]
    return Result(
        text='\n'.join(
            [
                f'{row["path"]}, with line numbers'
                + (
                    '. [outside Imbi] is not in the file: it marks a line'
                    ' that came from outside.'
                    if 'external' in trust
                    else ''
                ),
                *lines,
            ]
        ),
        path=row['path'],
        version=row['version'],
        file_id=str(row['id']),
    )


async def _search(db: graph.Graph, access: Access, command: Command) -> Result:
    if not command.query:
        raise files.Invalid('search needs query')
    found = await memory.search(
        db,
        access.org_id,
        await _readable(db, access, command.path),
        command.query,
        _SEARCH_LIMIT,
        by_id=True,
    )
    return Result(
        text='\n\n'.join(
            f'## {row["path"]}'
            + (' (has text from outside Imbi)' * (row['trust'] == 'external'))
            + f'\n\n{row["chunk_text"].strip()}'
            for row in found
        )
        or 'Nothing found.'
    )


async def _create(db: graph.Graph, access: Access, command: Command) -> Result:
    if command.file_text is None:
        raise files.Invalid('create needs file_text')
    text = command.file_text
    return await _write(db, access, command, lambda _: text, None, text)


async def _str_replace(
    db: graph.Graph, access: Access, command: Command
) -> Result:
    old, new = command.old_str, command.new_str or ''
    if not old:
        raise files.Invalid('str_replace needs old_str')

    def change(row: memory.Row | None) -> str:
        content: str = row['content'] if row else ''
        if (count := content.count(old)) != 1:
            raise files.Invalid(
                f'old_str is in the file {count} times, and it must be there'
                ' one time'
            )
        return content.replace(old, new)

    return await _write(db, access, command, change, _seen(command))


async def _insert(db: graph.Graph, access: Access, command: Command) -> Result:
    at, text = command.insert_line, command.insert_text
    if at is None or not text:
        raise files.Invalid('insert needs insert_line and insert_text')

    def change(row: memory.Row | None) -> str:
        lines = files.lines_of(row['content'] if row else None)
        if at > len(lines):
            raise files.Invalid(f'The file has {len(lines)} lines')
        return '\n'.join(
            [*lines[:at], *text.removesuffix('\n').split('\n'), *lines[at:]]
        )

    return await _write(db, access, command, change, _seen(command), text)


async def _delete(db: graph.Graph, access: Access, command: Command) -> Result:
    return await _write(db, access, command, lambda _: None, _seen(command))


def _seen(command: Command) -> int:
    if command.version is None:
        raise files.Invalid('View the file before you edit it')
    return command.version


async def _write(
    db: graph.Graph,
    access: Access,
    command: Command,
    change: memory.Change,
    version: int | None,
    added: str = '',
) -> Result:
    author, path = await _writable(db, access, command.path)
    row = await memory.edit(
        db,
        access.org_id,
        path,
        change,
        author,
        version,
        by_id=True,
        file_id=command.file_id,
    )
    if row is None:
        return Result(text=f'Deleted {command.path}.', path=command.path)
    text = f'Saved {row["path"]}.'
    if added and (
        near := await memory.similar(
            db, access.org_id, access.read, command.path, added
        )
    ):
        text += (
            f' {near} has similar text. If both files say the same, keep it'
            ' in one of them.'
        )
    return Result(
        text=text,
        path=row['path'],
        version=row['version'],
        file_id=str(row['id']),
    )


_COMMANDS = {
    'view': _view,
    'search': _search,
    'create': _create,
    'str_replace': _str_replace,
    'insert': _insert,
    'delete': _delete,
}
