"""Report check: report a check on the work of a ticket (D9).

imbi-api writes the ``check.reported`` event for the engine
(``POST .../steps/{node_id}/report-check``), as the report-check route
does, with the workflow service account as the actor. A failed check
holds the promotions of the ticket, and a check that fails after Imbi
promoted the work sends the ticket back (ADR 0039). A workflow reports
``pending`` when its check starts, and the result under the same name
when it ends.
"""

import typing

import pydantic

from imbi.common.workflows import graph, step_type
from imbi.common.workflows.registry import slack

#: The commit of a check, and the slug of its environment. imbi-api
#: takes only these. The step also takes a reference that gives one.
SHA = r'[0-9a-fA-F]{7,40}'
ENVIRONMENT = r'[a-z0-9][a-z0-9_-]*'

Name = typing.Annotated[
    str,
    pydantic.Field(
        min_length=1,
        max_length=100,
        description='The name of the check. Only the latest report of '
        'each name counts.',
    ),
]
Value = float | typing.Annotated[str, pydantic.Field(max_length=200)]
Source = typing.Annotated[
    str,
    pydantic.Field(
        max_length=2000,
        description='A URL of the evidence, or a short text.',
    ),
]
#: How long a ``pending`` check waits for its result, in minutes.
DEFAULT_TIMEOUT_MINUTES = 60
MAX_TIMEOUT_MINUTES = 24 * 60
TimeoutMinutes = typing.Annotated[
    int,
    pydantic.Field(
        ge=1,
        le=MAX_TIMEOUT_MINUTES,
        description='For ``pending``: the minutes to wait for the result. '
        'After that, Imbi reports the check as failed with no result. '
        f'{DEFAULT_TIMEOUT_MINUTES} when empty. Not used for the other '
        'verdicts.',
    ),
]
SHA_DESCRIPTION = (
    'The commit that the check is about. With no commit, the check is '
    'about the ticket as a whole.'
)
ENVIRONMENT_DESCRIPTION = (
    'The slug of the environment that the check is about.'
)


class Params(pydantic.BaseModel):
    ticket: str = pydantic.Field(
        pattern=slack.TICKET,
        description='The ticket: a short id, for example T-12, or a '
        'reference such as {{ trigger.task_id }}.',
    )
    name: Name
    verdict: str = pydantic.Field(
        pattern=rf'^(?:pending|pass|fail|warn|{graph.REFERENCE})$',
        description='pending when the check starts, then pass, fail, or warn.',
    )
    value: Value | None = None
    baseline: Value | None = None
    delta: Value | None = None
    source: Source | None = None
    sha: str | None = pydantic.Field(
        default=None,
        pattern=rf'^(?:{SHA}|{graph.REFERENCE})$',
        description=SHA_DESCRIPTION,
    )
    environment: str | None = pydantic.Field(
        default=None,
        max_length=200,
        pattern=rf'^(?:{ENVIRONMENT}|{graph.REFERENCE})$',
        description=ENVIRONMENT_DESCRIPTION,
    )
    timeout_minutes: TimeoutMinutes | None = None


class Output(pydantic.BaseModel):
    task_id: str
    event_id: str


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    """The step reports a check on a ticket of the org."""
    return {'ticket:check'}


STEP = step_type.StepType(
    type='report_check',
    category='action',
    label='Report check',
    description='Reports a check on the work of a ticket, such as the '
    'health of a deploy.',
    params=Params,
    output=Output,
    sample_output={'task_id': 'T-1', 'event_id': 'sample'},
    side_effect=True,
    timeout_seconds=60,
    retries=2,
    required_permissions=required_permissions,
)
