"""The approvals of each deploy to an environment that requires one
(J24)."""

import typing

import fastapi
import pydantic

from imbi.api import deploy_approvals, release_periods
from imbi.api.auth import organizations as org_auth
from imbi.api.auth import permissions
from imbi.common import graph

deploy_approvals_router = fastapi.APIRouter(tags=['Deployments'])


class DeployApprovalCreate(pydantic.BaseModel):
    environment: str
    committish: str = pydantic.Field(min_length=1)
    reason: str | None = None


@deploy_approvals_router.get('/deploy-approvals')
async def list_deploy_approvals(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    _: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('project:read')),
    ],
    environment: str | None = None,
) -> list[deploy_approvals.DeployApproval]:
    """Return the newest approvals of deploys of the project. ``counts``
    tells whether the deploy gate counts the approval now. Any approval
    stops counting when the Approval Team of the environment changes.
    An approval that is not an override also stops counting when its
    approver leaves the Approval Team or is deleted. The approvals of
    an environment with no Approval Team have ``counts`` false."""
    return await deploy_approvals.approvals(
        db, org_slug, project_id, environment
    )


@deploy_approvals_router.post('/deploy-approvals', status_code=201)
async def approve_deploy(
    org_slug: str,
    project_id: str,
    data: DeployApprovalCreate,
    db: graph.Pool,
    org_id: org_auth.MemberOrgId,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('project:read')),
    ],
) -> deploy_approvals.DeployApproval:
    """Approve the deploy of one commit to an environment that requires
    it. Only a person can approve: a member of the team of the
    environment, or an administrator with ``initiative:override`` and a
    reason, which Imbi records as an override.

    Raises:
        400: The environment needs no approval, or the commit does not
            name one synced commit.
        403: The caller is not a person who can approve.
        404: No such project.

    """
    user = auth.require_user
    if user.is_service_account:
        raise fastapi.HTTPException(
            status_code=403, detail='Only a person can approve a deploy'
        )
    team = await deploy_approvals.team_of(db, org_slug, data.environment)
    if team is None:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Environment {data.environment!r} needs no approval',
        )
    override = not await deploy_approvals.is_member(
        db, org_slug, team.slug, user.email
    )
    if override and not (
        'initiative:override' in auth.permissions and data.reason
    ):
        raise fastapi.HTTPException(
            status_code=403,
            detail=(
                f'Only a member of the team {team.slug!r} can approve, or an '
                'administrator with a reason'
            ),
        )
    sha = await release_periods.resolve_sha(project_id, data.committish)
    if sha is None:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Commit {data.committish!r} does not name exactly one '
                'synced commit of the project'
            ),
        )
    approval = deploy_approvals.DeployApproval(
        environment=data.environment,
        sha=sha,
        team=team.slug,
        approved_by=user.email,
        reason=data.reason,
        override=override,
        counts=True,
    )
    return await deploy_approvals.approve(
        db, org_slug, org_id, project_id, approval, team.since
    )
