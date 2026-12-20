"""Ship the promotions of the stages of processes (ADR 0039).

imbi-api checks and queues them (``imbi.api.initiative_promote``). This
loop claims one at a time and ships it with the code of the release step,
as the ``imbi-workflows`` service account, so imbi-api applies the
controls of ADR 0017, the release periods, the gates, and the approvals
of environments. It reports each call of the step: call again later with
this state, shipped, failed, or refused.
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

_NODE = wf.Node(
    id='release',
    key='release',
    type='release',
    title='Release',
    position=wf.Position(x=0, y=0),
)

type Row = dict[str, typing.Any]


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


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
    if error is None:
        status = 'succeeded'
    elif output.get('status') == 'refused':
        status = 'refused'
    else:
        status = 'failed'
    return {
        'status': status,
        'output': output,
        'reason': None if error is None else str(error)[:2000],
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
        call = executors.Call(
            organization_id=str(claim['organization_id']),
            workflow_slug=SLUG,
            run_id=uuid.UUID(str(claim['id'])),
            node=_NODE,
            params={
                'project_id': claim['project_id'],
                'from_environment': claim['from_environment'],
                'environment': claim['to_environment'],
                'commit': claim['sha'],
            },
            state=dict(claim['state'] or {}),
            # The same for each call of one try, so imbi-api ships it once.
            idempotency_key=f'promotion:{claim["id"]}:{claim["attempt"]}',
        )
        try:
            found = result(await self._steps.run(call))
        except executors.StepError as e:
            if e.retry:
                found = {
                    'status': 'running',
                    'state': call.state,
                    'resume_at': (
                        _now()
                        + datetime.timedelta(
                            seconds=self._config.deploy_poll_seconds
                        )
                    ).isoformat(),
                }
            else:
                # imbi-api refused it. It checks the promotion again later.
                found = {'status': 'refused', 'reason': e.code}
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
