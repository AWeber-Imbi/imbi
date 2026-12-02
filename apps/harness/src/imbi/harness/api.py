"""The imbi-api routes that the runner and the executor call."""

import http
import json
import typing
import urllib.parse

import httpx

type Body = dict[str, typing.Any]

#: The most events that one :meth:`TaskApi.events` call returns.
EVENTS_PAGE = 1000
#: A workspace archive is up to 100 MiB.
WORKSPACE_TIMEOUT = 300.0


def items(body: Body, key: str) -> list[typing.Any]:
    """The list at ``key``; empty when it is missing or ``None``."""
    return typing.cast('list[typing.Any]', body.get(key) or [])


def _body(response: httpx.Response) -> Body:
    return typing.cast('Body', response.json())


def _pod(pod: str | None) -> dict[str, str]:
    """The ``pod`` query parameter of a claim, when the uid is known."""
    return {'pod': pod} if pod else {}


def _validation_error(error: Body) -> str:
    """One FastAPI validation error: ``field.path: why``."""
    path = '.'.join(str(part) for part in items(error, 'loc'))
    why = str(error.get('msg') or '')
    return f'{path}: {why}' if path else why


class Refused(Exception):
    """imbi-api refused a request. ``code`` is its error code."""

    def __init__(
        self, status: int, code: str, hint: str = '', reason: str = ''
    ) -> None:
        super().__init__(f'{status} {code}')
        self.status = status
        self.code = code
        #: What to change, for the model (``detail.hint``), if any.
        self.hint = hint
        #: The broker reason code (``detail.reason``), if any.
        self.reason = reason
        #: What went wrong, for a person: ``detail.message``, or the
        #: ``detail`` text. Empty when there is none.
        self.message = ''

    @property
    def detail(self) -> str:
        """The code, and the reason in parentheses when there is one:
        the model can then tell the person what to change (#646)."""
        return f'{self.code} ({self.reason})' if self.reason else self.code


class Api:
    def __init__(self, base_url: str, timeout: float = 10.0) -> None:
        self.http = httpx.AsyncClient(base_url=base_url, timeout=timeout)

    async def post(
        self, path: str, token: str, **kwargs: typing.Any
    ) -> httpx.Response:
        return await self.request('POST', path, token, **kwargs)

    async def request(
        self, method: str, path: str, token: str, **kwargs: typing.Any
    ) -> httpx.Response:
        response = await self.http.request(
            method,
            path,
            headers={'Authorization': f'Bearer {token}'},
            **kwargs,
        )
        if response.is_error:
            code = str(response.status_code)
            try:
                decoded = response.json()
            except ValueError:
                decoded = None
            detail = (
                typing.cast('Body', decoded).get('detail')
                if isinstance(decoded, dict)
                else None
            )
            hint = reason = ''
            message = detail if isinstance(detail, str) else ''
            if isinstance(detail, list):
                # A validation error (422): say which field and why.
                message = '; '.join(
                    _validation_error(typing.cast('Body', item))
                    for item in typing.cast('list[object]', detail)
                    if isinstance(item, dict)
                )
            if isinstance(detail, dict):
                fields = typing.cast('Body', detail)
                code = str(fields.get('error', code))
                hint = str(fields.get('hint') or '')
                reason = str(fields.get('reason') or '')
                message = str(fields.get('message') or '')
            refused = Refused(response.status_code, code, hint, reason)
            refused.message = message
            raise refused
        return response

    async def pool_token(self, client_id: str, client_secret: str) -> str:
        """Exchange the pool credential for an access token."""
        response = await self.http.post(
            '/auth/token',
            data={
                'grant_type': 'client_credentials',
                'client_id': client_id,
                'client_secret': client_secret,
            },
        )
        if response.status_code != http.HTTPStatus.OK:
            raise Refused(response.status_code, 'invalid_pool_credential')
        return str(response.json()['access_token'])

    async def register(
        self, token: str, pool: str, instance: str, image_version: str
    ) -> Body:
        response = await self.post(
            '/harness/runners',
            token,
            json={
                'pool': pool,
                'instance': instance,
                'image_version': image_version,
            },
        )
        return _body(response)

    async def heartbeat(
        self, runner_id: str, token: str, tasks: list[str] | None = None
    ) -> dict[str, str]:
        """Renew the lease, and the agent API tokens of ``tasks``.

        Only the status renews the lease. Return the new API tokens by
        short id; a body that is not what imbi-api sends gives none.
        """
        response = await self.post(
            f'/harness/runners/{runner_id}/heartbeat',
            token,
            json={'tasks': tasks} if tasks else None,
        )
        try:
            renewed = typing.cast(
                'dict[str, Body]', response.json().get('api_tokens') or {}
            )
            return {
                str(short_id): str(value['token'])
                for short_id, value in renewed.items()
            }
        except (ValueError, AttributeError, KeyError, TypeError):
            return {}

    async def claim(
        self, runner_id: str, token: str, wait: int, pod: str | None = None
    ) -> Body | None:
        """Claim a chain. ``pod`` is the pod uid, for the proxy token."""
        response = await self.post(
            f'/harness/runners/{runner_id}/claim',
            token,
            params={'wait': wait, **_pod(pod)},
            timeout=wait + 10,
        )
        return (
            None
            if response.status_code == http.HTTPStatus.NO_CONTENT
            else _body(response)
        )

    async def chain_claim(
        self, runner_id: str, token: str, pod: str | None = None
    ) -> Body | None:
        """Claim the oldest queued child task of the runner's chain."""
        response = await self.post(
            f'/harness/runners/{runner_id}/chain/claim',
            token,
            params=_pod(pod),
        )
        return (
            None
            if response.status_code == http.HTTPStatus.NO_CONTENT
            else _body(response)
        )

    async def finish(self, runner_id: str, token: str) -> None:
        await self.post(f'/harness/runners/{runner_id}/finish', token)

    async def egress_destinations(self, token: str) -> list[Body]:
        """Every egress destination, deleted ones too (pool token)."""
        response = await self.request('GET', '/harness/egress-sync', token)
        return typing.cast(
            'list[Body]', items(_body(response), 'destinations')
        )

    async def report_applied(self, token: str, applied: list[Body]) -> None:
        """The ``{slug, generation}`` of each policy that exists."""
        await self.request(
            'PUT', '/harness/egress-sync', token, json={'applied': applied}
        )

    async def create_resolution(self, agent_token: str, body: Body) -> Body:
        response = await self.post(
            '/harness/secret-resolutions', agent_token, json=body
        )
        return _body(response)

    async def materialize(self, executor_token: str, body: Body) -> Body:
        response = await self.post(
            '/harness/executor/secret-materializations',
            executor_token,
            json=body,
        )
        return _body(response)

    async def release(self, executor_token: str, resolution_id: str) -> Body:
        response = await self.post(
            f'/harness/executor/secret-resolutions/{resolution_id}/release',
            executor_token,
        )
        return _body(response)


class TaskApi:
    """The ADR 0020 harness routes of one task, with its agent token."""

    def __init__(
        self, client: Api, token: str, organization: str, short_id: str
    ) -> None:
        self.client = client
        self.token = token
        self.path = f'/organizations/{organization}/tickets/{short_id}'
        self.short_id = short_id

    async def _call(self, path: str, body: Body | None = None) -> Body:
        response = await self.client.post(
            self.path + path, self.token, json=body
        )
        return _body(response)

    async def open_session(self, key: str, instance: str) -> Body:
        return await self._call(
            '/sessions', {'session_key': key, 'harness_instance': instance}
        )

    async def heartbeat(self, session_id: str) -> Body:
        return await self._call(f'/sessions/{session_id}/heartbeat')

    async def close_session(self, session_id: str, reason: str) -> Body:
        return await self._call(
            f'/sessions/{session_id}/close', {'reason': reason}
        )

    async def append_events(self, session_id: str, events: list[Body]) -> Body:
        return await self._call(
            '/events', {'session_id': session_id, 'events': events}
        )

    async def report_usage(self, body: Body) -> Body:
        return await self._call('/usage', body)

    async def set_outcome(
        self,
        outcome: str,
        reason: str | None,
        structured_output: Body | None = None,
    ) -> Body:
        body: Body = {'outcome': outcome, 'reason': reason}
        if structured_output is not None:
            body['structured_output'] = structured_output
        return await self._call('/outcome', body)

    async def hand_off(self, session_id: str, body: Body) -> Body:
        """Give the task to a person and end the session (ADR 0028)."""
        return await self._call(f'/sessions/{session_id}/hand-off', body)

    async def create_resolution(self, body: Body) -> Body:
        return await self.client.create_resolution(
            self.token, {'short_id': self.short_id, **body}
        )

    async def open_request(self, body: Body) -> Body:
        return await self._call('/requests', body)

    async def events(self, after_seq: int) -> list[Body]:
        """The events after ``after_seq`` (the harness route)."""
        response = await self.client.request(
            'GET',
            f'/harness/tickets/{self.short_id}/events',
            self.token,
            params={'after_seq': after_seq, 'limit': EVENTS_PAGE},
        )
        return typing.cast('list[Body]', response.json())

    async def history(self, max_seq: int) -> Body:
        """The ticket history for a new session, oldest first. Comments
        after ``max_seq`` are left out: the session reads them as events."""
        response = await self.client.request(
            'GET',
            f'/harness/tickets/{self.short_id}/history',
            self.token,
            params={'max_seq': max_seq},
        )
        return _body(response)

    async def create_child(self, body: Body) -> Body:
        response = await self.client.post(
            f'/harness/tickets/{self.short_id}/children', self.token, json=body
        )
        return _body(response)

    async def attach_project(self, project: str) -> Body:
        """Associate a project, by id or slug, with this task."""
        response = await self.client.request(
            'PUT',
            f'/harness/tickets/{self.short_id}/projects/'
            f'{urllib.parse.quote(project, safe="")}',
            self.token,
        )
        return _body(response)

    async def add_link(self, body: Body) -> Body:
        """Add a link, for example a pull request, to this task."""
        response = await self.client.request(
            'POST',
            f'/harness/tickets/{self.short_id}/links',
            self.token,
            json=body,
        )
        return _body(response)

    async def detach_project(self, project: str) -> Body:
        """Remove a project, by id or slug, from this task."""
        response = await self.client.request(
            'DELETE',
            f'/harness/tickets/{self.short_id}/projects/'
            f'{urllib.parse.quote(project, safe="")}',
            self.token,
        )
        return _body(response)

    # --- Swarm tickets (ADR 0029) ------------------------------------

    async def swarm(self) -> Body:
        """The run, the version, and the project run of a swarm ticket."""
        response = await self.client.request(
            'GET', f'{self.path}/swarm', self.token
        )
        return _body(response)

    async def _swarm(self, method: str, path: str, body: Body) -> None:
        await self.client.request(
            method, f'{self.path}/swarm{path}', self.token, json=body
        )

    async def swarm_candidates(self, project_ids: list[str]) -> None:
        """The candidates of the planner, before the GitHub checks."""
        await self._swarm('PUT', '/candidates', {'project_ids': project_ids})

    async def swarm_selections(self, rows: list[Body], *, done: bool) -> None:
        await self._swarm('POST', '/selections', {'rows': rows, 'done': done})

    async def swarm_external_write(self, kind: str, target: str) -> None:
        """Record an external write before it is sent."""
        await self._swarm(
            'POST', '/external-writes', {'kind': kind, 'target': target}
        )

    async def swarm_branch_head(
        self, branch: str, head: str | None, by: str
    ) -> None:
        await self._swarm(
            'PUT', '/branch-heads', {'branch': branch, 'head': head, 'by': by}
        )

    async def swarm_workspace(self) -> bytes:
        """The workspace archive that a ``resume`` attempt starts from."""
        response = await self.client.request(
            'GET',
            f'{self.path}/swarm/workspace',
            self.token,
            timeout=WORKSPACE_TIMEOUT,
        )
        return response.content

    async def swarm_workspace_upload(
        self, archive: bytes, resume: Body, engine_version: str, fmt: int
    ) -> None:
        """Store the workspace archive of a failed project run."""
        await self.client.request(
            'PUT',
            f'{self.path}/swarm/workspace',
            self.token,
            files={
                'archive': ('workspace.tar.gz', archive, 'application/gzip')
            },
            data={
                'resume': json.dumps(resume),
                'engine_version': engine_version,
                'format': str(fmt),
            },
            timeout=WORKSPACE_TIMEOUT,
        )

    async def check_tool(self, tool_key: str) -> Body:
        """Count a call against the tool's rate limit, across runners."""
        response = await self.client.post(
            f'/harness/tickets/{self.short_id}/tool-calls/check',
            self.token,
            json={'tool_key': tool_key},
        )
        return _body(response)
