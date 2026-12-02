"""Run workflow: start another workflow's manual trigger.

The step starts a child run of the target's active version, with
``inputs`` as the trigger payload. With ``wait``, it takes
``Succeeded`` when the child run closes :data:`SUCCEEDED` or is
:data:`SKIPPED` as a duplicate, else ``Failed``; without it,
``Succeeded`` once the child run exists.
"""

import typing

import pydantic

from imbi.common.workflows import graph, step_type

SLUG_PATTERN = r'^[a-z0-9]+(-[a-z0-9]+)*$'

SUCCEEDED = 'succeeded'
#: The status of a child run that repeats the dedupe key of an
#: earlier run of the target. That run did the work, or is doing it.
SKIPPED = 'skipped'

InputName = typing.Annotated[
    str, pydantic.StringConstraints(pattern=graph.KEY_PATTERN)
]


class Params(pydantic.BaseModel):
    workflow: str = pydantic.Field(
        pattern=SLUG_PATTERN,
        description='The slug of the workflow to start. It must be '
        'active and have a manual trigger.',
        json_schema_extra={'x-imbi-source': 'workflow'},
    )
    trigger: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='The node id of the manual trigger to start, when '
        'the workflow has more than one.',
        json_schema_extra={'x-imbi-manual-trigger': 'workflow'},
    )
    inputs: dict[InputName, pydantic.JsonValue] = pydantic.Field(
        default={},
        description='A value for each input of the manual trigger. '
        'Templates are allowed.',
        json_schema_extra={'x-imbi-manual-inputs': 'workflow'},
    )
    wait: pydantic.StrictBool = pydantic.Field(
        default=True,
        description='Wait for the run to close, and take Failed when it '
        'fails, is cancelled, or times out.',
    )


class Output(pydantic.BaseModel):
    workflow: str
    run_id: str
    status: str


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    return {'workflow:run'}


STEP = step_type.StepType(
    type='run_workflow',
    category='action',
    label='Run workflow',
    description="Starts another workflow's manual trigger.",
    params=Params,
    output=Output,
    sample_output={
        'workflow': 'remediate',
        'run_id': '00000000-0000-0000-0000-000000000000',
        'status': 'succeeded',
    },
    ports=('Succeeded', 'Failed'),
    side_effect=True,
    idempotent=True,
    timeout_seconds=3600,
    retries=2,
    required_permissions=required_permissions,
)
