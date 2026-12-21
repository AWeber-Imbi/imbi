"""Ship the promotions of the stages of processes (ADR 0039).

imbi-api checks and queues them (``imbi.api.initiative_promote``). This
loop claims one at a time and ships it with the code of the release step,
as the ``imbi-workflows`` service account, so imbi-api applies the
controls of ADR 0017, the release periods, the gates, and the approvals
of environments. It reports each call of the step: call again later with
this state, shipped, failed, or refused. A claim of the kind ``rollback``
runs the rollback step instead, to the last healthy release.
"""

import asyncio
import contextlib
import datetime
import logging
import typing
import uuid

from imbi.common.workflows import graph as wf
from imbi.workflows import executors, settings

LOGGER = logging.getLogger(__name__)

#: The ``workflow_slug`` of the calls. No workflow has it: a slug has no
#: ``:``.
SLUG = 'imbi:promotion'

_NODES = {
    'promote': wf.Node(
        id='release',
        key='release',
        type='release',
        title='Release',
        position=wf.Position(x=0, y=0),
    ),
    'rollback': wf.Node(
        id='rollback',
        key='rollback',
        type='rollback',
        title='Rollback',
        position=wf.Position(x=0, y=0),
    ),
}

type Row = dict[str, typing.Any]


def result(
    outcome: executors.Outcome,
) -> Row:
    """The result of a call of the release step, for imbi-api."""
    if outcome.resume_at is not None:
        return {
            'status': 'running',
            'state': outcome.state,
            'resume_at': outcome.resume_at.isoformat(),
        }
    output: Row = outcome.output or {}
    error = output.get('error')
    if not (outcome.failed or error is not None):
        return {'status': 'succeeded', 'output': output, 'reason': None}
    # A failed deployment has no error, only its status.
    reason = error or output.get('status') or 'failed'
    return {
        'status': 'refused' if output.get('status') == 'refused' else 'failed',
        'output': output,
        'reason': str(reason)[:2000],
    }


class Promoter:
    """Claims the promotions that are due, and ships them."""

    def __init__(
        self,
        api: executors.Api,
        steps: executors.Executors,
        config: settings.Workflows,
    ) -> None:
        self._api = api
        self._steps = steps
        self._config = config

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                worked = await self.once()
            except Exception:  # the next poll tries again
                LOGGER.exception('A promotion failed')
                worked = False
            if worked:
                continue
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    stop.wait(), timeout=self._config.poll_interval
                )

    async def once(self) -> bool:
        """Claim one promotion and call the release step for it. Return
        whether one was due."""
        try:
            claim = await self._api.request('POST', '/promotions/claims')
        except executors.StepError as e:
            LOGGER.warning('No promotion claimed: %s', e.code)
            return False
        if not claim:
            return False
        kind = claim['kind']
        params: Row = {
            'project_id': claim['project_id'],
            'environment': claim['to_environment'],
        }
        if kind == 'rollback':
            params['target'] = 'last_healthy'
            params['avoid_commit'] = claim['sha']
        else:
            params['from_environment'] = claim['from_environment']
            params['commit'] = claim['sha']
        call = executors.Call(
            organization_id=str(claim['organization_id']),
            workflow_slug=SLUG,
            run_id=uuid.UUID(str(claim['id'])),
            node=_NODES[kind],
            params=params,
            state=dict(claim['state'] or {}),
            # The same for each call of one try, so imbi-api ships it once.
            idempotency_key=f'promotion:{claim["id"]}:{claim["attempt"]}',
        )
        try:
            found = result(await self._steps.run(call))
        except executors.StepError as e:
            if e.retry:
                found = result(
                    executors.Outcome(
                        resume_at=datetime.datetime.now(datetime.UTC)
                        + datetime.timedelta(
                            seconds=self._config.deploy_poll_seconds
                        ),
                        state=call.state,
                    )
                )
            else:
                # The step turns a refusal into its output. This outcome
                # is not known, so the promotion is not tried again.
                found = {'status': 'failed', 'reason': e.code}
        try:
            await self._api.request(
                'POST',
                f'/promotions/{claim["id"]}/claims/{claim["claim"]}/result',
                json=found,
            )
        except executors.StepError as e:
            # The claim opens again after its timeout.
            LOGGER.warning(
                'The result of promotion %s is lost: %s', claim['id'], e.code
            )
        return True
