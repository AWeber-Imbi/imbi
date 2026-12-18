"""The reads and the edits of the ``memory_read`` and ``memory_edit``
workflow steps (ADR 0036)."""

import dataclasses
import typing

import fastapi

from imbi.api import memory
from imbi.api.memory import commands, files, subjects
from imbi.common import graph
from imbi.common.workflows.registry import memory_edit, memory_read

_SEARCH_LIMIT = 10

#: Not ``agents/``: these are the working files of one agent.
_WRITE = ('people/', 'projects/', 'teams/', 'org/')


def _refused(error: str, message: str) -> fastapi.HTTPException:
    return fastapi.HTTPException(
        status_code=422, detail={'error': error, 'message': message}
    )


async def read(
    db: graph.Graph, org_id: str, params: memory_read.Params
) -> dict[str, typing.Any]:
    """Return the output of a ``memory_read`` step.

    Raises:
        422: ``memory_not_found``.

    """
    try:
        path = files.check_folder(params.path)
        if params.query:
            found = await memory.search(
                db, org_id, [path], params.query, _SEARCH_LIMIT
            )
            found = [row | {'text': row['chunk_text']} for row in found]
        elif path.endswith('.md'):
            row = await memory.read(db, org_id, path)
            if row is None:
                raise files.Invalid(f'There is no file {path}')
            return row
        else:
            found = await memory.listing(db, org_id, [path])
    except files.Invalid as err:
        raise _refused('memory_not_found', str(err)) from err
    if not found:
        raise _refused('memory_not_found', 'Nothing found')
    return {'path': path, 'files': found}


async def edit(
    db: graph.Graph,
    org_id: str,
    slug: str,
    run: dict[str, typing.Any],
    params: memory_edit.Params,
    *,
    literal: bool,
) -> dict[str, typing.Any]:
    """Make the edit of a ``memory_edit`` step and return its output.

    ``literal`` is true when a person started the run and the step's
    text is literal in the workflow; only then is the write ``member``.

    Raises:
        422: ``memory_refused``.

    """
    access = commands.Access(
        org_id,
        memory.Author(
            slug,
            'member' if literal else 'external',
            {'kind': 'workflow', 'workflow': slug, 'run_id': str(run['id'])},
        ),
        read=_WRITE,
        write=_WRITE,
    )
    command = commands.Command.model_validate(params.model_dump())
    if params.command != 'create':
        # A step has no view before it, so it edits the file as it is.
        # Read and edit the path with the id of its subject: a slug
        # change between the two cannot move the edit to another file.
        try:
            command.path, _ = await subjects.resolve(
                db, org_id, files.check_path(params.path)
            )
            row = await memory.read(db, org_id, command.path, by_id=True)
        except files.Invalid as err:
            raise _refused('memory_refused', str(err)) from err
        if row is None:
            raise _refused('memory_refused', f'There is no file {params.path}')
        command.version = row['version']
        # Write only to that file: if its subject is deleted, the slug
        # match of the id path cannot move the edit to another subject.
        access = dataclasses.replace(access, write=(command.path,))
    result = await commands.run(db, access, command)
    if result.error:
        raise _refused('memory_refused', result.text)
    return {
        # A delete gives the path of the command, which has the id.
        'path': params.path if result.version is None else result.path,
        'version': result.version,
        'message': result.text,
    }
