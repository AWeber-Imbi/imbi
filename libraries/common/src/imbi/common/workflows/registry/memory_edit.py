"""Edit memory: create, change, or delete a memory file (ADR 0036).

imbi-api makes the edit for the engine
(``POST .../steps/{node_id}/memory-edit``), with the commands of the
``memory`` tool of agents. What a run writes has the trust ``member``
when a person started it, else ``external``.
"""

import typing

import pydantic

from imbi.common.workflows import step_type

#: The most characters of a text.
MAX_TEXT_LENGTH = 256 * 1024

Command = typing.Literal['create', 'str_replace', 'insert', 'delete']

#: The parameters that each command needs.
_NEEDS: dict[str, tuple[str, ...]] = {
    'create': ('file_text',),
    'str_replace': ('old_str',),
    'insert': ('insert_line', 'insert_text'),
    'delete': (),
}


class Params(pydantic.BaseModel):
    command: Command = pydantic.Field(
        default='create',
        description='create makes a new file, str_replace changes text that '
        'is in the file one time, insert adds lines, and delete removes '
        'the file.',
    )
    path: str = pydantic.Field(
        min_length=1,
        max_length=600,
        description='The file, for example projects/billing-api/deploys.md. '
        'A workflow cannot edit preferences.md or the files of an agent.',
    )
    file_text: str | None = pydantic.Field(
        default=None,
        max_length=MAX_TEXT_LENGTH,
        description='create: the text. It starts with YAML frontmatter '
        'between --- lines, with type and description.',
    )
    old_str: str | None = pydantic.Field(
        default=None,
        max_length=MAX_TEXT_LENGTH,
        description='str_replace: the text to replace.',
    )
    new_str: str | None = pydantic.Field(
        default=None,
        max_length=MAX_TEXT_LENGTH,
        description='str_replace: the new text. Empty removes the old text.',
    )
    insert_line: int | None = pydantic.Field(
        default=None,
        ge=0,
        description='insert: the line after which the text goes. The '
        'frontmatter counts.',
    )
    insert_text: str | None = pydantic.Field(
        default=None,
        max_length=MAX_TEXT_LENGTH,
        description='insert: the text to add.',
    )

    @pydantic.model_validator(mode='after')
    def _has_what_the_command_needs(self) -> typing.Self:
        for name in _NEEDS[self.command]:
            if getattr(self, name) in (None, ''):
                raise ValueError(f'{self.command} needs {name}')
        return self


class Output(pydantic.BaseModel):
    path: str
    #: The version of the file after the edit. ``None`` after a delete.
    version: int | None = None
    #: What imbi-api says about the edit: also why it was refused, or
    #: which file has similar text.
    message: str = ''


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    return {'memory:write'}


STEP = step_type.StepType(
    type='memory_edit',
    category='action',
    label='Edit memory',
    description='Creates, changes, or deletes a memory file.',
    params=Params,
    output=Output,
    sample_output={
        'path': 'projects/sample/deploys.md',
        'version': 1,
        'message': 'Saved projects/sample/deploys.md.',
    },
    ports=('Saved', 'Refused'),
    side_effect=True,
    timeout_seconds=60,
    required_permissions=required_permissions,
)
