"""The work loop of the PM agent (ADR 0040).

For each organization of its service account, imbi-pm claims the next
work of the PM agent from imbi-api, runs the ``imbi-pm/plan`` prompt
one time with the facts of the claim, and marks the claim done with the
proposal. imbi-api checks the proposal, and applies it or holds it for
a person.
imbi-api finds the model and its credential, and records the cost of
the call (``POST /organizations/{org}/prompts/run``), so imbi-pm holds
no provider credential and cannot read the database.

A claim that is not done opens again after 10 minutes, so a failed
model call is tried again later.
"""

import asyncio
import contextlib
import json
import logging
import typing

import httpx

from imbi.common.api import credentials
from imbi.pm import settings

LOGGER = logging.getLogger(__name__)
DONE_TRIES = 3

#: The prompt that makes the proposal. An organization can override it
#: in the prompt CMS (ADR 0035).
PROMPT = 'imbi-pm/plan'


def _field(
    name: str, description: str, value_type: str = 'string'
) -> dict[str, typing.Any]:
    """An optional field of an action."""
    return {
        'name': name,
        'type': value_type,
        'description': description,
        'required': False,
    }


#: The structured answer of the model: the proposal. Imbi applies
#: ``create_ticket``, ``create_analysis_ticket``, ``change_ticket``,
#: ``move_ticket``, ``ask_person``, ``close_ticket``, ``rank_ticket``,
#: ``answer_request``, and ``state_conflict``. It records
#: ``recommend_level`` for a person, and refuses the other kinds.
OUTPUT_FIELDS: list[dict[str, typing.Any]] = [
    {
        'name': 'reasoning',
        'type': 'string',
        'description': 'First, think: what the facts show, and why you '
        'propose these actions or none. People read this.',
    },
    {
        'name': 'reply',
        'type': 'string',
        'description': 'The answer to the newest messages of people. Empty '
        'when no message waits for one.',
    },
    {
        'name': 'summary',
        'type': 'string',
        'description': 'One or two sentences about the state of the work',
    },
    {
        'name': 'actions',
        'type': 'array',
        'items': 'object',
        'description': 'The actions to propose. Empty when none is needed.',
        'fields': [
            {
                'name': 'action',
                'type': 'string',
                'description': 'create_ticket, create_analysis_ticket, '
                'change_ticket, move_ticket, ask_person, close_ticket, '
                'rank_ticket, answer_request, state_conflict, or '
                'recommend_level',
            },
            {
                'name': 'reason',
                'type': 'string',
                'description': 'Why, from the facts',
            },
            # One schema serves all the kinds, and close_ticket and
            # rank_ticket have no title: Imbi checks them per kind.
            _field('title', 'The title of the ticket'),
            _field('description', 'What the assignee must do'),
            _field(
                'assignee',
                'The email of a person or the slug of an agent. Empty: '
                'the team that owns the projects',
            ),
            _field('projects', 'Project slugs, with commas between them'),
            _field(
                'prerequisites',
                'Ticket ids, or #n for action n of this list, with commas '
                'between them',
            ),
            _field('document', 'The id of the spec document'),
            _field('version', 'The version of the spec document', 'integer'),
            _field('part', 'The part of the spec that the ticket serves'),
            _field(
                'ticket',
                'The id of the ticket to change, move, close, rank, or '
                'ask about, or of the ticket of the question',
            ),
            _field(
                'from_stage',
                'For move_ticket: the stage that the ticket is in now',
            ),
            _field(
                'stage',
                'For move_ticket: the stage to move it to, required. For '
                'create_ticket: the stage to start in, or empty for the '
                'first stage',
            ),
            _field('question', 'For ask_person: the question'),
            _field('request', 'For answer_request: the id of the question'),
            _field('answer', 'For answer_request: the answer'),
            _field(
                'to_person',
                'For answer_request: true when the facts do not answer it',
                'boolean',
            ),
            _field(
                'after',
                'For rank_ticket: the id of the ticket to go after. Empty: '
                'first',
            ),
            _field('level', 'For recommend_level: low, medium, or high'),
            _field(
                'other', 'For state_conflict: the key of the other initiative'
            ),
            _field(
                'first',
                'For state_conflict: the key of the initiative that goes '
                'first',
            ),
            _field(
                'need',
                'For state_conflict: the email of the person or the slug of '
                'the project that both initiatives need',
            ),
            _field(
                'effect',
                'For state_conflict: the effect on the target date of each '
                'initiative',
            ),
        ],
    },
]

#: Seconds that imbi-api holds a claim request until work is due.
CLAIM_WAIT = 25
#: The least seconds between two claims that found no work.
MIN_ROUND = 5.0

HTTP_NO_CONTENT = 204
HTTP_UNAUTHORIZED = 401


class Api:
    """imbi-api as the service account of imbi-pm."""

    def __init__(self, client: httpx.AsyncClient, config: settings.PM) -> None:
        self._client = client
        self._config = config
        self.credentials = credentials.ClientCredentials(
            client,
            config.api_base_url,
            config.sa_client_id,
            config.sa_client_secret,
            'IMBI_PM_SA',
        )

    async def request(
        self,
        method: str,
        path: str,
        json_body: dict[str, typing.Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        """Call imbi-api. Raise :class:`httpx.HTTPStatusError` for a
        4xx or 5xx response."""
        response = await self._client.request(
            method,
            self._config.api_base_url + path,
            json=json_body,
            headers={
                **(headers or {}),
                'Authorization': f'Bearer {await self.credentials.token()}',
            },
        )
        if response.status_code == HTTP_UNAUTHORIZED:
            # A rotated secret or a revoked token: get a new one next time.
            self.credentials.invalidate()
        response.raise_for_status()
        return response


class Planner:
    """Claims the work of the PM agent and runs the prompt for it."""

    def __init__(self, api: Api, config: settings.PM) -> None:
        self.api = api
        self.config = config

    async def organizations(self) -> list[str]:
        """The slugs of the organizations of the service account."""
        response = await self.api.request('GET', '/organizations/')
        orgs = typing.cast('list[dict[str, typing.Any]]', response.json())
        return [str(org['slug']) for org in orgs]

    async def work_once(self, org: str) -> bool:
        """Claim and do one unit of work in ``org``.

        Returns:
            ``True`` when a claim was done, so there can be more work.
            ``False`` when there is no work, or the model call failed
            and the claim stays open.

        """
        base = f'/organizations/{org}/pm-agent/claims'
        response = await self.api.request('POST', f'{base}?wait={CLAIM_WAIT}')
        if response.status_code == HTTP_NO_CONTENT:
            return False
        claim = typing.cast('dict[str, typing.Any]', response.json())
        try:
            run = await self.api.request(
                'POST',
                f'/organizations/{org}/prompts/run',
                {
                    'ref': PROMPT,
                    # One JSON string: the template quotes it as data.
                    'variables': {'facts': json.dumps(claim, indent=2)},
                    'output_fields': OUTPUT_FIELDS,
                },
                # A retry of the same claim does not pay for a second call.
                {'Idempotency-Key': str(claim['id'])},
            )
        except httpx.HTTPError as error:
            await self._report(base, claim, error)
            LOGGER.warning(
                'The model call for claim %s in %s failed; the claim opens '
                'again later',
                claim['id'],
                org,
                exc_info=True,
            )
            return False
        answer = typing.cast('dict[str, typing.Any]', run.json())
        result = typing.cast(
            'dict[str, typing.Any]', answer.get('result') or {}
        )
        actions = typing.cast('list[object]', result.get('actions') or [])
        LOGGER.info(
            'PM agent proposal for %s claim %s in %s (cost %s USD): '
            '%d actions',
            claim['kind'],
            claim['id'],
            org,
            answer.get('cost_usd'),
            len(actions),
        )
        # The proposal has the text of the organization: not at info.
        LOGGER.debug('PM agent proposal %s: %s', claim['id'], result)
        # A done that does not arrive opens the claim again, with a new
        # id, and the model call runs again. Try a few times first. A
        # key from the facts is not safe: the call store keeps a failed
        # call for its key, so the claim could never run again.
        proposal = {
            'summary': str(result.get('summary') or ''),
            'actions': actions,
            'cost_usd': answer.get('cost_usd'),
            'reply': str(result.get('reply') or ''),
            'reasoning': str(result.get('reasoning') or ''),
        }
        for attempt in range(DONE_TRIES):
            try:
                await self.api.request(
                    'POST', f'{base}/{claim["id"]}/done', proposal
                )
                break
            except httpx.HTTPError:
                if attempt == DONE_TRIES - 1:
                    raise
                await asyncio.sleep(2**attempt)
        return True

    async def _report(
        self,
        base: str,
        claim: dict[str, typing.Any],
        error: httpx.HTTPError,
    ) -> None:
        """Show a failed model call in the conversation of the initiative.
        The daily pass has no initiative."""
        if claim['kind'] != 'wake':
            return
        if isinstance(error, httpx.HTTPStatusError):
            if error.response.status_code == HTTP_UNAUTHORIZED:
                return  # The token of imbi-pm is refused: it cannot report.
            code = str(error.response.status_code)
            text = error.response.text
        else:
            code, text = type(error).__name__, str(error)
        try:
            await self.api.request(
                'POST',
                f'{base}/{claim["id"]}/failed',
                {
                    'code': code,
                    'error': f'The model call failed. {code}: {text}'[:2000],
                },
            )
        except httpx.HTTPError:
            LOGGER.warning(
                'Could not record the failure of claim %s',
                claim['id'],
                exc_info=True,
            )

    async def run_org(self, org: str, stop: asyncio.Event) -> None:
        """Claim and do the work of ``org`` until ``stop`` is set."""
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            # An API that does not hold the request is not asked at once.
            until = loop.time() + MIN_ROUND
            try:
                if await self.work_once(org):
                    continue  # there can be more work: no sleep
            except Exception:
                LOGGER.exception('PM agent work in %s failed', org)
                until = loop.time() + self.config.poll_interval
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(
                    stop.wait(), timeout=until - loop.time()
                )

    async def run_forever(self, stop: asyncio.Event) -> None:
        """Run one task for each organization, so that a slow one does
        not hold up the others, until ``stop`` is set."""
        tasks: dict[str, asyncio.Task[None]] = {}
        try:
            while not stop.is_set():
                try:
                    found = set(await self.organizations())
                except Exception:
                    LOGGER.exception('Could not read the organizations')
                else:
                    for org in tasks.keys() - found:
                        tasks.pop(org).cancel()
                    for org in found - tasks.keys():
                        tasks[org] = asyncio.create_task(
                            self.run_org(org, stop)
                        )
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(
                        stop.wait(), timeout=self.config.poll_interval
                    )
        finally:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
