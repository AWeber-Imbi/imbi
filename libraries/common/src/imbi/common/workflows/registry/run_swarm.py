"""Run swarm: start a run of a swarm and wait for it to end (ADR 0029).

The run uses the active version of the swarm, in the organization of
the workflow. The step takes ``Succeeded`` when the run is
:data:`FINISHED` and no project run is in :data:`FAILED_STATES`, else
``Failed``. A paused run is not ended: the step waits until a person
resumes or cancels it.
"""

import decimal
import typing

import pydantic

from imbi.common.workflows import step_type
from imbi.common.workflows.registry import agent, run_workflow

#: The run states that end a run.
ENDED = frozenset({'finished', 'cancelled', 'failed'})
FINISHED = 'finished'
#: The project run states that make the step take ``Failed``.
FAILED_STATES = frozenset({'failed', 'conflict', 'interrupted'})
#: The project run states that the output counts.
COUNTED = (
    'succeeded',
    'failed',
    'skipped',
    'conflict',
    'interrupted',
    'cancelled',
)

#: The one template that an item of ``project_ids`` can be: the project
#: that the gateway matched to the webhook delivery. imbi-api reads it
#: from the run's origin, not from run input.
TRIGGER_PROJECT = agent.TRIGGER_PROJECT

Target = typing.Literal[
    'project_ids', 'project_type', 'all_projects', 'repository_url'
]


class Params(pydantic.BaseModel):
    swarm: str = pydantic.Field(
        pattern=run_workflow.SLUG_PATTERN,
        description='The slug of the swarm. It must have an active version.',
        json_schema_extra={'x-imbi-source': 'swarm'},
    )
    target: Target = pydantic.Field(
        default='project_ids',
        description='The projects of the run. The filter of the swarm '
        'applies to a project type and to all projects.',
    )
    project_ids: list[str] = pydantic.Field(
        default=[],
        max_length=10_000,
        description='Project ids, or references to them. '
        f'``{TRIGGER_PROJECT}`` is the project that the webhook '
        'delivery matched.',
        json_schema_extra={
            'x-imbi-source': 'project',
            'x-imbi-shown-when': {'target': 'project_ids'},
        },
    )
    project_type: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='The slug of a project type.',
        json_schema_extra={
            'x-imbi-source': 'project_type',
            'x-imbi-shown-when': {'target': 'project_type'},
        },
    )
    repository_url: str | None = pydantic.Field(
        default=None,
        min_length=1,
        description='The URL of one repository.',
        json_schema_extra={'x-imbi-shown-when': {'target': 'repository_url'}},
    )
    dry_run: pydantic.StrictBool = pydantic.Field(
        default=False,
        description='Report what would change. Nothing is pushed.',
    )
    concurrency: int = pydantic.Field(
        default=1, ge=1, le=100, description='Project runs at one time.'
    )
    exit_on_error: pydantic.StrictBool = pydantic.Field(
        default=False,
        description='Cancel the project runs that are not started when '
        'one fails.',
    )
    cost_limit: decimal.Decimal | None = pydantic.Field(
        default=None,
        ge=0,
        max_digits=14,
        decimal_places=6,
        description='USD. Reaching it pauses the run. Defaults to the '
        'organization limit.',
    )
    include_archived: pydantic.StrictBool = pydantic.Field(
        default=False, description='Include archived projects.'
    )

    @pydantic.model_validator(mode='after')
    def _target_given(self) -> typing.Self:
        given = {
            'project_ids': bool(self.project_ids),
            'project_type': self.project_type is not None,
            'all_projects': True,
            'repository_url': self.repository_url is not None,
        }
        if not given[self.target]:
            raise ValueError(f'{self.target} is required for this target')
        return self


class Output(pydantic.BaseModel):
    swarm: str
    run_id: str
    #: The state of the run: finished, cancelled, or failed.
    state: str
    succeeded: int
    failed: int
    skipped: int
    conflict: int
    interrupted: int
    cancelled: int


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    return {'swarm:run', 'project:read'}


STEP = step_type.StepType(
    type='run_swarm',
    category='action',
    label='Run swarm',
    description='Starts a run of a swarm and waits for it to end.',
    params=Params,
    output=Output,
    sample_output={
        'swarm': 'python-312-upgrade',
        'run_id': '00000000-0000-0000-0000-000000000000',
        'state': 'finished',
        'succeeded': 180,
        'failed': 9,
        'skipped': 18,
        'conflict': 0,
        'interrupted': 0,
        'cancelled': 0,
    },
    ports=('Succeeded', 'Failed'),
    side_effect=True,
    idempotent=True,
    # A run can take days.
    timeout_seconds=None,
    retries=2,
    required_permissions=required_permissions,
)
