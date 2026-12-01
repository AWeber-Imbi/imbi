"""Deployment recorded trigger: a deployment that Imbi records starts a
run.

imbi-api starts the run after the deployment write commits, for a
deployment that the gateway (a GitHub ``deployment_status``) or an Imbi
promote reports as finished
(:mod:`imbi.api.workflows.deployment_trigger`). A resync backfill and a
deployment more than three hours old start no run.
"""

import typing

import pydantic

from imbi.common.workflows import step_type

#: The step type, and the origin kind of the runs that it starts.
TYPE = 'deployment_recorded'

#: The outcome of a finished deployment. A ``rolled_back`` deployment
#: is a ``failure``.
Status = typing.Literal['success', 'failure']

#: The most pull requests in the output of one run.
MAX_PULL_REQUESTS = 100


class Params(pydantic.BaseModel):
    environments: list[str] = pydantic.Field(
        default=[],
        description='Start a run only for a deployment to one of these '
        'environments (slugs). Empty means any environment.',
    )
    statuses: list[Status] = pydantic.Field(
        default=[],
        description='Start a run only for a deployment that ended with '
        'one of these statuses. Empty means any status.',
    )
    projects: list[str] = pydantic.Field(
        default=[],
        description='Start a run only for a deployment of one of these '
        'projects (ids). Empty means any project.',
    )


class PullRequest(pydantic.BaseModel):
    url: str
    number: int
    title: str
    #: The head branch. Empty when pr-sync has not recorded it.
    branch: str
    #: The GitHub login of the author.
    author: str
    #: The GitHub login of the person who merged it. Empty when pr-sync
    #: has not recorded it.
    merged_by: str
    #: The Imbi tickets of the pull request: ``T-<n>`` in its title or
    #: branch, and the tickets that link it.
    ticket_keys: list[str]


class Output(pydantic.BaseModel):
    #: The id of the project.
    project: str
    project_slug: str
    #: The slug of the environment.
    environment: str
    status: Status
    #: The tag of the release, or its commit when it has no tag.
    version: str | None
    #: The commit of the release, as Imbi stores it (often the short
    #: form).
    sha: str | None
    #: The commit of the previous successful deployment of the project
    #: to the environment. ``None`` when there is none.
    previous_sha: str | None
    #: The person who deployed it, when Imbi knows.
    performed_by: str | None
    #: ``sha`` is the commit of a successful deployment to the
    #: environment older than the previous one.
    is_rollback: bool
    #: The pull requests merged after ``previous_sha`` up to ``sha``, at
    #: most :data:`MAX_PULL_REQUESTS`, oldest merge first.
    pull_requests: list[PullRequest]
    #: The ticket keys of all the pull requests, sorted.
    ticket_keys: list[str]


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    """The run payload tells what each project deployed. The activator
    must be able to read deployments."""
    return {'project:deployment:read'}


STEP = step_type.StepType(
    type=TYPE,
    category='trigger',
    label='Deployment recorded',
    description='A finished deployment that Imbi records starts a run.',
    params=Params,
    output=Output,
    sample_output={
        'project': 'project-1',
        'project_slug': 'web',
        'environment': 'production',
        'status': 'success',
        'version': '1.4.0',
        'sha': 'a1b2c3d',
        'previous_sha': '9f8e7d6',
        'performed_by': 'person@example.com',
        'is_rollback': False,
        'pull_requests': [
            {
                'url': 'https://github.com/example/web/pull/42',
                'number': 42,
                'title': 'Fix the sample bug (T-12)',
                'branch': 'fix/t-12-sample-bug',
                'author': 'octocat',
                'merged_by': 'hubot',
                'ticket_keys': ['T-12'],
            }
        ],
        'ticket_keys': ['T-12'],
    },
    trigger=True,
    required_permissions=required_permissions,
)
