"""The promotions of the stages of processes, for imbi-workflows
(ADR 0039).

:mod:`imbi.api.initiative_promote` queues them. imbi-workflows claims
one, ships it with the code of the release step, and reports the result.
The routes serve every organization, as the workflow engine does.
"""

import datetime
import typing
import uuid

import fastapi
import pydantic

from imbi.api import initiative_promote
from imbi.common import graph
from imbi.common.auth import permissions

promotions_router = fastapi.APIRouter(
    prefix='/promotions', tags=['Initiatives']
)


def _engine(
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(permissions.require_permission('initiative:promote')),
    ],
) -> permissions.AuthContext:
    """Refuse each caller but the imbi-workflows service account. The
    routes serve every organization, so an administrator of one must not
    reach the promotions of another."""
    account = auth.service_account
    if account is None or account.slug != permissions.WORKFLOWS_ACCOUNT:
        raise fastapi.HTTPException(
            status_code=403, detail='Only imbi-workflows ships promotions'
        )
    return auth


PromoteAuth = typing.Annotated[
    permissions.AuthContext, fastapi.Depends(_engine)
]


class PromotionClaim(pydantic.BaseModel):
    """A promotion to ship: release ``sha``, which ``from_environment``
    runs, to ``to_environment``. A ``rollback`` rolls ``to_environment``
    back to its last healthy release."""

    id: uuid.UUID
    kind: typing.Literal['promote', 'rollback'] = 'promote'
    claim: uuid.UUID = pydantic.Field(
        description='Give it back with the result.'
    )
    organization_id: str
    project_id: str
    from_environment: str
    to_environment: str
    sha: str
    attempt: int = pydantic.Field(
        description='One more for each try after a refusal. Put it in the '
        'idempotency key.'
    )
    state: dict[str, typing.Any] = pydantic.Field(
        description='The state of the release step from its last call.'
    )


@promotions_router.post(
    '/claims',
    response_model=PromotionClaim,
    responses={204: {'description': 'No promotion is due.'}},
)
async def claim_promotion(
    db: graph.Pool, _: PromoteAuth
) -> PromotionClaim | fastapi.Response:
    """Claim the promotion that is due first, for imbi-workflows. A claim
    with no result in 10 minutes opens again.

    Raises:
        403: The caller is not imbi-workflows with
            ``initiative:promote``.

    """
    found = await initiative_promote.claim(db)
    if found is None:
        return fastapi.Response(status_code=204)
    return PromotionClaim.model_validate(found)


class PromotionResult(pydantic.BaseModel):
    """What the release step did with a claim."""

    status: typing.Literal['running', 'succeeded', 'failed', 'refused'] = (
        pydantic.Field(
            description='``running``: call the step again at '
            '``resume_at`` with ``state``. ``refused``: Imbi refused the '
            'promotion, and checks it again later.'
        )
    )
    state: dict[str, typing.Any] = pydantic.Field(
        default_factory=dict[str, typing.Any]
    )
    resume_at: datetime.datetime | None = None
    output: dict[str, typing.Any] | None = pydantic.Field(
        default=None, description='The output of the release step.'
    )
    reason: str | None = pydantic.Field(default=None, max_length=2000)

    @pydantic.model_validator(mode='after')
    def _resume(self) -> typing.Self:
        if (self.status == 'running') != (self.resume_at is not None):
            raise ValueError('only a promotion that runs has resume_at')
        return self


@promotions_router.post(
    '/{promotion_id}/claims/{claim_id}/result', status_code=204
)
async def finish_promotion(
    promotion_id: uuid.UUID,
    claim_id: uuid.UUID,
    data: PromotionResult,
    db: graph.Pool,
    _: PromoteAuth,
) -> None:
    """Record what the release step did with a claimed promotion.

    Raises:
        403: The caller is not imbi-workflows with
            ``initiative:promote``.
        404: The claim is not open: it timed out, or it has a result.

    """
    result: initiative_promote.Wait | initiative_promote.Done
    if data.status == 'running':
        result = initiative_promote.Wait(
            data.state, typing.cast('datetime.datetime', data.resume_at)
        )
    else:
        result = initiative_promote.Done(data.status, data.output, data.reason)
    if not await initiative_promote.finish(db, promotion_id, claim_id, result):
        raise fastapi.HTTPException(
            status_code=404, detail='The claim is not open'
        )
