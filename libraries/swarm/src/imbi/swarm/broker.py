"""The broker: transports with no credential (ADR 0029, D12).

The engine holds no token. Each client sends its requests to the runner
over a local unix socket, and the runner does the operation with a
credential. The README of this library has the wire protocol.
"""

from __future__ import annotations

import typing

import httpx

from imbi.swarm import errors, hooks, models

if typing.TYPE_CHECKING:
    import pathlib

BASE_URL = 'http://broker'
WOULD_WRITE_HEADER = 'X-Swarm-Would-Write'
READ_METHODS = frozenset({'GET', 'HEAD', 'OPTIONS'})


async def report_write(response: httpx.Response) -> None:
    """An httpx response hook: report each write as an external write.

    Each client of the engine and each git operation of the broker use
    it, so every write comes through one place. A 4xx answer (also 429)
    tells that nothing was written, so it is not reported, and a retry
    is not counted as a write. In a dry run, the would-write answer is
    reported.
    """
    request = response.request
    if request.method in READ_METHODS or response.is_client_error:
        return
    await hooks.emit(
        models.ProjectEventKind.external_write,
        method=request.method,
        url=str(request.url),
    )


class Broker(typing.Protocol):
    """The operations that the engine asks the runner to do."""

    def transport(self) -> httpx.AsyncBaseTransport:
        """Return a new transport for an HTTP client of the engine.

        The GitHub, Imbi, and Jira clients send their requests through
        it, below ``BASE_URL``.
        """
        ...

    async def push(
        self, repository: pathlib.Path, branch: str, commit: str
    ) -> None:
        """Push ``commit`` of the local ``repository`` to ``branch``.

        Raises ``errors.BranchConflict`` when the runner refuses it.
        """
        ...

    async def delete_branch(self, branch: str) -> None:
        """Delete ``branch`` (a push of an empty ref).

        Raises ``errors.BranchConflict`` when the runner refuses it.
        """
        ...


class UnixSocketBroker:
    """A broker that is the runner, at a unix socket (HTTP over UDS)."""

    def __init__(self, path: str | pathlib.Path) -> None:
        self.path = str(path)

    def transport(self) -> httpx.AsyncBaseTransport:
        return httpx.AsyncHTTPTransport(uds=self.path)

    async def push(
        self, repository: pathlib.Path, branch: str, commit: str
    ) -> None:
        await self._git(
            'push',
            {
                'repository': str(repository),
                'branch': branch,
                'commit': commit,
            },
        )

    async def delete_branch(self, branch: str) -> None:
        await self._git('delete-branch', {'branch': branch})

    async def run_session(
        self, body: dict[str, typing.Any]
    ) -> dict[str, typing.Any]:
        """Ask the runner to run a Claude Code session. The runner
        enforces the timeout of the session."""
        async with httpx.AsyncClient(
            transport=self.transport(),
            base_url=BASE_URL,
            timeout=None,  # noqa: S113
        ) as client:
            response = await client.post('/swarm/session', json=body)
        return response.raise_for_status().json()

    async def _git(self, operation: str, body: dict[str, str]) -> None:
        async with httpx.AsyncClient(
            transport=self.transport(),
            base_url=BASE_URL,
            timeout=300.0,
            event_hooks={'response': [report_write]},
        ) as client:
            response = await client.post(f'/git/{operation}', json=body)
        if response.status_code == httpx.codes.CONFLICT:
            raise errors.BranchConflict(response.text)
        response.raise_for_status()


def would_write(response: httpx.Response) -> bool:
    """Return True when the broker did not do a write (a dry run)."""
    return response.headers.get(WOULD_WRITE_HEADER) == 'true'


class DryRunValue:
    """The answer of a write that a dry run did not do.

    An action keeps it in place of the answer (for example, in
    ``context.variables``). Each later use of it raises
    ``errors.SkippedInDryRun``, so the action that uses it ends as
    "skipped in a dry run" (P0 execution contract, item 4).
    """

    def __init__(self, source: str) -> None:
        self.source = source

    def __repr__(self) -> str:
        return f'<DryRunValue of {self.source}>'

    def _skip(self, *_args: object) -> typing.NoReturn:
        raise errors.SkippedInDryRun(
            f'uses the answer of {self.source}, which a dry run did not write'
        )

    def __getattr__(self, name: str) -> typing.NoReturn:
        # copy, pickle, and pydantic probe for dunder names.
        if name.startswith('__'):
            raise AttributeError(name)
        self._skip()

    __str__ = __bool__ = __len__ = __iter__ = _skip
    __getitem__ = __contains__ = __eq__ = _skip
    __hash__ = object.__hash__
