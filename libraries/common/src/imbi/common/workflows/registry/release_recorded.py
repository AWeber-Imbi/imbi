"""Release recorded trigger: a release of a releasable project (a
library) that Imbi records starts a run.

A releasable project is never deployed, so ``deployment_recorded``
never starts for it. imbi-api starts the run after it records the
release: when it cuts the tag of the release, or when the release
workflow that it started finishes and the tag exists
(:mod:`imbi.api.workflows.release_trigger`). A release more than three
hours old starts no run.
"""

import typing

import pydantic

from imbi.common.workflows import step_type
from imbi.common.workflows.registry import deployment_recorded

#: The step type, and the origin kind of the runs that it starts.
TYPE = 'release_recorded'

#: The pull request of a run's output: the same as a deployment's.
PullRequest = deployment_recorded.PullRequest


class Params(pydantic.BaseModel):
    projects: list[str] = pydantic.Field(
        default=[],
        description='Start a run only for a release of one of these '
        'projects (ids). Empty means any project.',
    )


class Output(pydantic.BaseModel):
    #: The id of the project.
    project: str
    project_slug: str
    #: The tag of the release.
    version: str
    #: The commit of the tag, as Imbi stores it (often the short form).
    sha: str | None
    #: The tag of the previous release of the project. ``None`` when
    #: there is none.
    previous_version: str | None
    #: The commit of ``previous_version``.
    previous_sha: str | None
    #: The person who cut the release, when Imbi knows.
    performed_by: str | None
    #: The URL of the release on the code host, when there is one.
    release_url: str | None
    #: The pull requests merged after ``previous_sha`` up to ``sha``, at
    #: most :data:`deployment_recorded.MAX_PULL_REQUESTS`, oldest merge
    #: first.
    pull_requests: list[PullRequest]
    #: The ticket keys of all the pull requests, sorted.
    ticket_keys: list[str]


def required_permissions(_params: dict[str, typing.Any]) -> set[str]:
    """The run payload tells what each project released. The activator
    must be able to read releases, which are under deployments."""
    return {'project:deployment:read'}


STEP = step_type.StepType(
    type=TYPE,
    category='trigger',
    label='Release recorded',
    description='A release of a releasable project (a library) that '
    'Imbi records starts a run.',
    params=Params,
    output=Output,
    sample_output={
        'project': 'project-1',
        'project_slug': 'client-lib',
        'version': '2.3.0',
        'sha': 'a1b2c3d',
        'previous_version': '2.2.1',
        'previous_sha': '9f8e7d6',
        'performed_by': 'person@example.com',
        'release_url': 'https://github.com/example/client-lib/releases/'
        'tag/2.3.0',
        'pull_requests': [
            {
                'url': 'https://github.com/example/client-lib/pull/42',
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
