"""Get ticket: read a ticket and the pull requests that carry its key.

imbi-api reads the ticket for the engine
(``POST .../steps/{node_id}/get-ticket``), so the step sees what a
person with ``ticket:read`` sees.
"""

import typing

import pydantic

from imbi.common.workflows import step_type
from imbi.common.workflows.registry import agent, slack


class Params(pydantic.BaseModel):
    ticket: str = pydantic.Field(
        pattern=slack.TICKET,
        description='The ticket: a short id, for example T-12, or a '
        'reference such as {{ trigger.task_id }}.',
    )


PullRequestState = typing.Literal['open', 'draft', 'merged', 'closed']


class ProjectEnvironment(pydantic.BaseModel):
    """An environment of the project of a pull request."""

    slug: str
    #: Ends one promotion pipeline. The list is flat, so a later
    #: environment can start another, independent pipeline.
    terminal: bool = False


class PullRequest(pydantic.BaseModel):
    """A pull request of the ticket."""

    url: str
    #: ``owner/name`` of the repository, from the URL.
    repo: str | None = None
    number: int | None = None
    #: ``None`` when Imbi has no record of the pull request.
    state: PullRequestState | None = None
    #: When it merged, as an ISO timestamp. ``None`` until it merges.
    merged_at: str | None = None
    #: The merge commit. ``None`` until it merges, or when Imbi does not
    #: know it.
    merge_sha: str | None = None
    #: The slugs of the environments whose current deployment started
    #: after the merge, so it holds the merge.
    environments: list[str] = pydantic.Field(default_factory=list[str])
    #: The environments of the project of the pull request, in
    #: promotion order (``sort_order``), so a workflow can tell how far
    #: the pull request got in its own chain. A pull request of several
    #: projects has the union of theirs. Empty when the project has no
    #: environments or Imbi has no record of the pull request.
    project_environments: list[ProjectEnvironment] = pydantic.Field(
        default_factory=list[ProjectEnvironment]
    )


class Output(agent.TicketAttributes):
    #: The short id of the ticket, such as ``T-12``.
    task_id: str
    #: The status of the ticket. ``None`` when the ticket is not found.
    status: str | None = None
    #: How a closed ticket ended. ``None`` while it is open.
    outcome: str | None = None
    outcome_reason: str | None = None
    description: str | None = None
    #: How the ticket was made: ``human``, ``schedule``, ``webhook``, a
    #: workflow run, or a parent ticket.
    origin_kind: str | None = None
    #: The email of the person accountable for the ticket.
    owner: str | None = None
    #: ``agent`` or ``person``: who holds the ticket.
    assignee_kind: str | None = None
    #: The email of the person who holds the ticket. ``None`` when an
    #: agent holds it.
    assignee: str | None = None
    #: The ``stage`` custom field: the delivery stage of the ticket.
    stage: str | None = None
    #: An agent session is open on the ticket now.
    session_open: bool = False
    #: The status of the workflow run in ``origin.workflow_run_id``
    #: (``queued``, ``running``, ``succeeded``, ``failed``, ``timed_out``,
    #: or ``cancelled``). Only tickets an agent step made carry that
    #: reference. ``None`` when it is missing, malformed, or matches no
    #: run of the organization.
    workflow_run_status: str | None = None
    #: The pull requests linked to the ticket, and the ones whose title
    #: or head branch carries its short id.
    pull_requests: list[PullRequest] = pydantic.Field(
        default_factory=list[PullRequest]
    )


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    """The step reads a ticket of the org."""
    return {'ticket:read'}


STEP = step_type.StepType(
    type='get_ticket',
    category='action',
    label='Get ticket',
    description='Reads a ticket, its delivery stage, and its pull requests.',
    params=Params,
    output=Output,
    sample_output={
        'task_id': 'T-1',
        'status': 'open',
        'outcome': None,
        'outcome_reason': None,
        'description': 'Fix the sample bug.',
        'origin_kind': 'human',
        'owner': 'person@example.com',
        'assignee_kind': 'person',
        'assignee': 'person@example.com',
        'stage': 'in_review',
        'session_open': False,
        'workflow_run_status': 'succeeded',
        'pull_requests': [
            {
                'url': 'https://github.com/example/sample/pull/7',
                'repo': 'example/sample',
                'number': 7,
                'state': 'merged',
                'merged_at': '2026-01-30T15:04:05+00:00',
                'merge_sha': None,
                'environments': ['testing'],
                'project_environments': [
                    {'slug': 'testing', 'terminal': False},
                    {'slug': 'staging', 'terminal': False},
                    {'slug': 'production', 'terminal': True},
                ],
            }
        ],
        **agent.SAMPLE_ATTRIBUTES,
    },
    ports=('Found', 'Not found'),
    timeout_seconds=60,
    retries=2,
    required_permissions=required_permissions,
)
