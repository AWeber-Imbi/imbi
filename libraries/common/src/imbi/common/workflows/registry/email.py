"""Email: send a message to Imbi users and teams of the organization."""

import typing

import pydantic

from imbi.common import email
from imbi.common.workflows import step_type


class Recipient(pydantic.BaseModel):
    kind: typing.Literal['user', 'team']
    id: str = pydantic.Field(min_length=1)


class _Recipients(pydantic.BaseModel):
    to: list[Recipient] = pydantic.Field(min_length=1)


class Params(email.EmailContent, _Recipients):
    """The recipients, then the content (the editor shows that order).

    A saved step can hold a template as its ``action_url``
    (``{{ run.url }}``). The send checks the rendered value against
    :class:`~imbi.common.email.EmailContent`.
    """

    action_url: str | None = pydantic.Field(
        default=None,
        pattern=r'^(https?://\S+|\{\{.*)$',
        description='The link of the button: an http or https URL.',
    )


class Output(pydantic.BaseModel):
    recipients: list[str]


STEP = step_type.StepType(
    type='email',
    category='action',
    label='Send email',
    description='Sends an email to users and teams in the organization.',
    params=Params,
    output=Output,
    sample_output={'recipients': ['person@example.com']},
    side_effect=True,
    timeout_seconds=120,
)
