"""Webhook trigger: a gateway Webhook delivery starts a run."""

import typing

import pydantic

from imbi.common import json_pointer
from imbi.common.workflows import step_type

_POINTER = pydantic.TypeAdapter(json_pointer.JsonPointer)


class Params(pydantic.BaseModel):
    webhook_id: str = pydantic.Field(
        min_length=1, description='The id of an existing gateway Webhook.'
    )
    filter: str | None = pydantic.Field(
        default=None,
        description='A CEL expression. A delivery starts a run only when '
        'it is true.',
    )
    delivery_id_selector: str | None = pydantic.Field(
        default=None,
        description='A JSON pointer to the id of the delivery. Leave it '
        'empty to use the id that the integration reads from the request.',
    )

    @pydantic.field_validator('delivery_id_selector')
    @classmethod
    def _check_pointer(cls, value: str | None) -> str | None:
        # The gateway refuses a pointer that is not valid. Refuse it here
        # too, so that the binding does not sync a rule that skips all
        # deliveries. An empty value keeps the default id.
        if value:
            _POINTER.validate_python(value)
        return value


class Output(pydantic.BaseModel):
    payload: dict[str, typing.Any]
    #: The id of the project that the gateway matched to the delivery,
    #: for templates. An agent step reads its project from the run's
    #: origin instead, which run input cannot change.
    project: str | None = None


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    """imbi-workflows writes a gateway rule on the Webhook for this
    trigger. The activator must be able to write that rule.
    """
    return {'webhook:update'}


STEP = step_type.StepType(
    type='webhook',
    category='trigger',
    label='Webhook',
    description='A delivery to a gateway Webhook starts a run.',
    params=Params,
    output=Output,
    sample_output={'payload': {}},
    trigger=True,
    required_permissions=required_permissions,
)
