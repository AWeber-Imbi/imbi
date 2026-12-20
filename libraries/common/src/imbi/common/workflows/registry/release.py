"""Release: cut a new tag at a commit and promote it, as the UI does.

With no environments, the step only cuts the release, for a project that
releases and does not deploy.
"""

import typing

import pydantic

from imbi.common.workflows import step_type
from imbi.common.workflows.registry import deploy


class Params(pydantic.BaseModel):
    project_id: str = pydantic.Field(min_length=1)
    from_environment: str = pydantic.Field(
        default='',
        description='The environment that runs the commit. Empty, with '
        'no environment: only cut the release.',
    )
    environment: str = pydantic.Field(
        default='',
        description='The environment to release to. Empty, with no '
        'from_environment: only cut the release.',
    )
    commit: str = pydantic.Field(min_length=1)
    tag: str = pydantic.Field(
        default='',
        description='Empty: drafted from the commits that the environment '
        'does not run yet.',
    )
    release_notes: str = pydantic.Field(
        default='', description='Markdown. Empty: drafted with the tag.'
    )

    @pydantic.model_validator(mode='after')
    def _environments(self) -> typing.Self:
        if bool(self.from_environment) != bool(self.environment):
            raise ValueError(
                'set both from_environment and environment, or neither'
            )
        return self


class Output(pydantic.BaseModel):
    deployment_id: str
    #: The ``external_run_id`` of the ``Deployment`` that the release
    #: started. With a Release workflow, ``deployment_id`` is the build.
    deployment_run_id: str | None = None
    status: str
    tag: str | None
    release_notes: str
    #: The draft was made without the model.
    degraded: bool
    error: str | None


STEP = step_type.StepType(
    type='release',
    category='action',
    label='Release',
    description=(
        'Cuts a new tag at a commit and promotes it to an environment, then '
        'waits for the build and the rollout. With no environments, it only '
        'cuts the release.'
    ),
    params=Params,
    output=Output,
    sample_output={
        'deployment_id': 'sample',
        'deployment_run_id': 'sample',
        'status': 'success',
        'tag': '1.4.0',
        'release_notes': '- Add things',
        'degraded': False,
        'error': None,
    },
    ports=('Succeeded', 'Failed'),
    side_effect=True,
    timeout_seconds=3600,
    retries=2,
    required_permissions=deploy.required_permissions,
)
