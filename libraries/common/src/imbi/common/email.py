"""The content of an email: data that Imbi renders into its layout.

A sender gives data, not HTML. Imbi shows each part only when it is
set, in the order of the fields below, and escapes every value.
"""

import typing

import pydantic

#: The status pill. The colour of the callout follows it.
Status = typing.Literal['success', 'failure', 'warning', 'info']


class EmailField(pydantic.BaseModel):
    """One row of the key and value table."""

    key: str = pydantic.Field(min_length=1, max_length=100)
    value: str = pydantic.Field(max_length=2000)


class EmailContent(pydantic.BaseModel):
    """The parts of an email. Only ``subject`` is required."""

    subject: str = pydantic.Field(min_length=1)
    title: str | None = pydantic.Field(
        default=None, description='The heading. Default: the subject.'
    )
    label: str | None = pydantic.Field(
        default=None,
        description='A short label at the top right, e.g. Workflow alert.',
    )
    status: Status | None = None
    body: str | None = pydantic.Field(
        default=None,
        description='Plain text. A blank line starts a new paragraph.',
    )
    fields: list[EmailField] = pydantic.Field(
        default_factory=list,
        max_length=50,
        description='Rows of the key and value table, in order.',
    )
    callout: str | None = pydantic.Field(
        default=None,
        description='Text in a box below the table, e.g. an error.',
    )
    callout_label: str | None = None
    action_label: str | None = pydantic.Field(
        default=None, description='The text of the button.'
    )
    action_url: str | None = pydantic.Field(
        default=None,
        pattern=r'^https?://\S+$',
        description='The link of the button: an http or https URL.',
    )
    reason: str | None = pydantic.Field(
        default=None,
        description='Why the person got the email, below the card.',
    )

    @pydantic.field_validator('action_label', 'action_url', mode='before')
    @classmethod
    def _empty_is_unset(cls, value: object) -> object:
        """The editor saves a cleared field as ``''``."""
        return value or None

    @pydantic.model_validator(mode='after')
    def _action_is_whole(self) -> typing.Self:
        if bool(self.action_label) != bool(self.action_url):
            raise ValueError(
                'set both action_label and action_url, or neither'
            )
        return self
