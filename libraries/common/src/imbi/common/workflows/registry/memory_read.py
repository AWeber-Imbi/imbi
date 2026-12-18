"""Read memory: read a memory file, list a folder, or search (ADR 0036).

imbi-api reads for the engine (``POST .../steps/{node_id}/memory-read``).
"""

import typing

import pydantic

from imbi.common.workflows import step_type


class Params(pydantic.BaseModel):
    path: str = pydantic.Field(
        default='',
        max_length=600,
        description='A file, for example projects/billing-api/deploys.md, '
        'or a folder that ends with /. Empty is all the folders. A project, '
        'team, or agent can be a slug or an id.',
    )
    query: str | None = pydantic.Field(
        default=None,
        min_length=1,
        max_length=2000,
        description='Search the files of the folder for this text, by '
        'meaning and by words.',
    )


class File(pydantic.BaseModel):
    """A file of a folder, or a part of a file that a search found."""

    path: str
    title: str
    description: str
    #: ``external``, ``agent``, ``member``, or ``person``: the lowest
    #: trust of the lines of the file.
    trust: str
    #: The text that the search found. ``None`` in a list.
    text: str | None = None


class Output(pydantic.BaseModel):
    path: str
    #: The text of the file. ``None`` for a folder and a search.
    content: str | None = None
    version: int | None = None
    trust: str | None = None
    #: The files of the folder, or what the search found, best first.
    files: list[File] = pydantic.Field(default_factory=list[File])


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    return {'memory:read'}


STEP = step_type.StepType(
    type='memory_read',
    category='action',
    label='Read memory',
    description='Reads a memory file, lists a folder, or searches memory.',
    params=Params,
    output=Output,
    sample_output={
        'path': 'projects/sample/deploys.md',
        'content': '---\ntype: Reference\ndescription: Sample.\n---\n\nText\n',
        'version': 1,
        'trust': 'member',
        'files': [],
    },
    ports=('Found', 'Not found'),
    timeout_seconds=60,
    retries=2,
    required_permissions=required_permissions,
)
