"""The broker of a swarm task (ADR 0029, "The broker").

The engine runs as ``agent`` and holds no credential. Its clients send
HTTP/1.1 requests over a unix socket (the wire protocol is in
``libraries/swarm/README.md``). The runner checks each request against
the scope of the task, adds the credential, and sends it:

- GitHub reads: the :data:`GITHUB_READ` routes of the task repository
  (the planner: of each repository), with a ``swarm_read`` token.
- ``POST /github/repos/{o}/{r}/pulls``: the task repository, not the
  planner, with a ``swarm_write`` token.
- ``PUT`` and ``DELETE /github/repos/{o}/{r}/environments/{name}``: the
  task repository, only for a definition with a ``sync_environments``
  action, with a ``swarm_admin`` token. A ``PUT`` has no body, so it
  cannot change the protection rules of an environment. The names come
  from the project at run time, not from the definition: the broker
  checks the route only.
- ``PATCH /github/repos/{o}/{r}``: the task repository, only for a
  definition with an ``update_repository`` action, with a
  ``swarm_admin`` token. It sets only the attributes that those actions
  declare, each to a declared value; a templated value is checked by
  its key only.
- ``/imbi/api/organizations/{org}/...``: the organization of the task;
  a ``projects/{id}`` route and each write only for the task project;
  the planner reads only. With the agent API token, which acts for the
  activator of the version.
- ``/jira/...``: refused until the Jira plugin exists.
- ``POST /git/push`` and ``/git/delete-branch``: the task repository,
  branch ``imbi-automations/<slug>``, not the planner, with a
  ``swarm_write`` token. A definition with ``create_pull_request =
  false`` (its activator holds ``swarm:push_default_branch``) can also
  push to the default branch, only as a fast-forward of the recorded
  head. No delete of the default branch.

- A dry run gets the reads only: each write gets ``202`` with
  ``X-Swarm-Would-Write: true`` and no body.
- The runner records each write in imbi-api before it sends it, so a
  pod that is lost during a write is not taken for one that is lost
  before it.
- The runner does each push itself (:class:`Git`): a fixed remote URL,
  a fixed refspec, no hooks, and a repository and git configuration of
  its own that the workspace cannot change. It compares the remote head
  with the last recorded head, and pushes with that head as the lease.
  A different head or a refused push is ``409``.
- ``/swarm/...`` is the channel of the engine process: its spec, its
  events, the cancel check, the candidates of the planner, the result,
  and its Claude Code sessions (``POST /swarm/session``, not the
  planner). The runner runs each session as a task session, so the
  relays, the tool policy, and each tool decision stay in the runner.
"""

import asyncio
import contextlib
import json
import logging
import pathlib
import re
import shutil
import subprocess
import tempfile
import types
import typing
import urllib.parse

from imbi.harness import gitsafe, privilege
from imbi.swarm.broker import READ_METHODS, WOULD_WRITE_HEADER

if typing.TYPE_CHECKING:
    from collections import abc

    import httpx

LOGGER = logging.getLogger(__name__)

type Body = dict[str, typing.Any]
type Reply = tuple[int, dict[str, str], bytes]

#: The largest request body from the engine.
BODY_LIMIT = 32 * 1024 * 1024
#: The request headers that go to GitHub, Imbi, and Jira.
_FORWARDED = ('accept', 'content-type', 'x-github-api-version')
#: The response headers that go back to the engine.
_RETURNED = ('content-type', 'link', 'retry-after', 'x-ratelimit-remaining')
#: A GitHub repository route: ``/repos/{owner}/{name}`` and the rest.
_REPOSITORY = re.compile(
    r'/repos/(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+)'
    r'(?P<rest>/.*)?'
)
#: The read routes below a repository that the engine calls: the
#: repository, file contents, the git tree, pull requests with their
#: reviews, comments, and check runs, workflow runs with their jobs and
#: logs, and environments (ADR 0029).
GITHUB_READ = re.compile(
    r'|/contents/.+'
    r'|/git/trees/[^/]+'
    r'|/pulls(/[0-9]+(/reviews|/comments)?)?'
    r'|/commits/[^/]+/check-runs'
    r'|/actions/runs(/[0-9]+/jobs)?'
    r'|/actions/jobs/[0-9]+/logs'
    r'|/environments'
)
_ENVIRONMENT = re.compile(r'/environments/[^/]+')
_IMBI = re.compile(r'/api/organizations/(?P<org>[^/]+)(?P<rest>/.*)?')
_PROJECT = re.compile(r'/projects/(?P<id>[^/]+)')
_SHA = re.compile(r'[0-9a-f]{40}([0-9a-f]{24})?')
GIT_TIMEOUT = 600.0
_AGENT_ENV = {
    'PATH': '/usr/local/bin:/usr/bin:/bin',
    'HOME': '/nonexistent',
    'GIT_CONFIG_NOSYSTEM': '1',
}


class Conflict(Exception):
    """The remote branch is not at the recorded head, or the remote
    refused the push."""


class GitError(Exception):
    """A git command failed for a reason that is not a conflict."""


def json_value(value: typing.Any) -> str:
    """A repository attribute value in one form, to compare values."""
    return json.dumps(value, sort_keys=True, separators=(',', ':'))


def _dot_segments(path: str) -> bool:
    """A ``.`` or ``..`` segment, also percent-encoded: a server could
    resolve it to a route outside the scope."""
    return any(
        part in {'.', '..'} for part in urllib.parse.unquote(path).split('/')
    )


class Scope(typing.NamedTuple):
    """What the engine of one task may do through the broker."""

    organization: str
    planner: bool
    dry_run: bool
    #: The task project (a project run).
    project_id: str | None = None
    #: ``owner/name`` of the task repository, in lower case.
    repository: str | None = None
    #: The branches that a push or a delete may change.
    branches: frozenset[str] = frozenset()
    #: The definition has a ``sync_environments`` action: environment
    #: writes. The definition declares no environment names (they are
    #: the environments of the project at run time), so the broker
    #: allows each name, as it allows each value of a templated
    #: attribute.
    environments: bool = False
    #: The default branch, when ``branches`` has it: a push must be a
    #: fast-forward, and no delete.
    default_branch: str | None = None
    #: The attributes that a ``PATCH`` of the repository can set, each
    #: with its declared values (:func:`json_value`). ``None``: the
    #: definition gives a template, so any value of that key. Empty:
    #: no ``update_repository`` action, so no ``PATCH``.
    repository_attributes: abc.Mapping[str, frozenset[str] | None] = (
        types.MappingProxyType({})
    )


def github_purpose(  # noqa: PLR0911 - one return for each rule
    method: str, path: str, scope: Scope
) -> str | None:
    """The token purpose of a GitHub request, or ``None``: refused."""
    if _dot_segments(path):
        return None
    if method in READ_METHODS and re.fullmatch(r'/repositories/[0-9]+', path):
        # The broker checks the repository of the answer (project run).
        return 'swarm_read'
    match = _REPOSITORY.fullmatch(path)
    if match is None:
        return None
    if not scope.planner and (
        f'{match["owner"]}/{match["name"]}'.lower() != scope.repository
    ):
        return None
    rest = match['rest'] or ''
    if method in READ_METHODS:
        return 'swarm_read' if GITHUB_READ.fullmatch(rest) else None
    if scope.planner:
        return None
    if method == 'POST' and rest == '/pulls':
        return 'swarm_write'
    if (
        scope.environments
        and method in {'PUT', 'DELETE'}
        and _ENVIRONMENT.fullmatch(rest)
    ) or (method == 'PATCH' and not rest and scope.repository_attributes):
        return 'swarm_admin'
    return None


def imbi_allowed(method: str, path: str, scope: Scope) -> bool:
    """Whether an Imbi API request is in the scope of the task."""
    match = _IMBI.fullmatch(path)
    if (
        match is None
        or match['org'] != scope.organization
        or _dot_segments(path)
    ):
        return False
    if scope.planner:
        return method in READ_METHODS
    project = _PROJECT.match(match['rest'] or '')
    if project is not None and project['id'] != scope.project_id:
        return False
    return method in READ_METHODS or project is not None


def write_kind(service: str, method: str, path: str) -> str:
    """The kind of an external write for imbi-api."""
    if service == 'github':
        return (
            'pull_request'
            if method == 'POST' and path.endswith('/pulls')
            else 'github'
        )
    return service


def _json(status: int, body: Body) -> Reply:
    return (
        status,
        {'content-type': 'application/json'},
        json.dumps(body).encode(),
    )


def _refused(status: int, error: str, message: str) -> Reply:
    return _json(status, {'error': error, 'message': message})


_WOULD_WRITE: Reply = (202, {WOULD_WRITE_HEADER: 'true'}, b'')


class Owner(typing.Protocol):
    """The task that the broker works for (:class:`imbi.harness.swarm.
    SwarmRun`)."""

    async def github_token(
        self,
        purpose: str,
        failed: str | None = None,
        repository: str | None = None,
    ) -> str:
        """A token of ``purpose``; a new one when ``failed`` is current.
        ``repository`` (``owner/name``, the planner only): a token of the
        installation of its owner."""
        ...

    def imbi_token(self) -> str: ...

    async def record_write(self, kind: str, target: str) -> None:
        """Record an external write in imbi-api, before it is sent."""
        ...

    async def record_head(
        self, branch: str, head: str | None, by: str
    ) -> None: ...

    def spec(self) -> Body: ...

    def cancelled(self) -> bool: ...

    async def take_events(self, body: Body) -> None:
        """Events of the engine; a ``possible_external_write`` is
        recorded before this returns."""
        ...

    async def set_candidates(self, project_ids: list[str]) -> None: ...

    def set_result(self, body: Body) -> None: ...

    async def run_session(self, request: Body) -> Body:
        """Run a Claude Code session for the engine."""
        ...


class Git:
    """The push and the branch delete of the runner (ADR 0029).

    git runs as ``runner`` in a bare repository of its own, with no
    hooks and no system or global configuration. The objects of the
    engine's commit come from the workspace as a pack that a git
    process of ``agent`` writes: the runner never runs git in the
    workspace, whose configuration and hooks the engine can change.
    """

    def __init__(
        self,
        env: abc.Mapping[str, str],
        scratch: pathlib.Path,
        *,
        protocols: tuple[str, ...] = (),
        as_agent: bool = True,
    ) -> None:
        self.env = {
            **_AGENT_ENV,
            'GIT_CONFIG_GLOBAL': '/dev/null',
            'GIT_TERMINAL_PROMPT': '0',
            **env,
        }
        self.scratch = scratch
        #: More transports for the unit tests (a ``file://`` remote).
        self.protocols = protocols
        #: Off in the unit tests: the export runs as the current user.
        self.as_agent = as_agent
        #: The export repository of the task: a push packs only the
        #: commits after the last export.
        self.export_dir: pathlib.Path | None = None
        self.exported: str | None = None

    def _git(self, *, credential: bool) -> list[str]:
        args = [
            'git',
            *gitsafe.config(credential=credential),
            '-c',
            'core.hooksPath=/dev/null',
        ]
        for protocol in self.protocols:
            args += ['-c', f'protocol.{protocol}.allow=always']
        return args

    async def _run(
        self, args: list[str], token: str | None = None
    ) -> tuple[int, str, str]:
        env = dict(self.env)
        with gitsafe.token_pipe(token, env) as pass_fds:
            process = await asyncio.create_subprocess_exec(
                *self._git(credential=token is not None),
                *args,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                pass_fds=pass_fds,
            )
        try:
            async with asyncio.timeout(GIT_TIMEOUT):
                out, err = await process.communicate()
        except TimeoutError:
            process.kill()
            raise GitError('git timed out') from None
        return (
            process.returncode or 0,
            out.decode(errors='replace'),
            err.decode(errors='replace'),
        )

    async def _repository(self) -> pathlib.Path:
        """The export repository; made at the first push."""
        if self.export_dir is None:
            dest = pathlib.Path(
                tempfile.mkdtemp(prefix='swarm-push-', dir=self.scratch)
            )
            code, _, err = await self._run(
                ['init', '--bare', '-q', '--', str(dest)]
            )
            if code != 0:
                shutil.rmtree(dest, ignore_errors=True)
                raise GitError(f'init failed: {err.strip()}')
            self.export_dir = dest
        return self.export_dir

    def close(self) -> None:
        """Remove the export repository."""
        if self.export_dir is not None:
            shutil.rmtree(self.export_dir, ignore_errors=True)
            self.export_dir = None
            self.exported = None

    async def remote_heads(
        self, url: str, branches: abc.Iterable[str], token: str | None
    ) -> tuple[str | None, dict[str, str | None]]:
        """The default branch and the head of each branch (``None``: it
        does not exist). The default branch has its head too."""
        wanted = list(dict.fromkeys(branches))
        code, out, err = await self._run(
            [
                'ls-remote',
                '--symref',
                '--',
                url,
                'HEAD',
                *(f'refs/heads/{b}' for b in wanted),
            ],
            token,
        )
        if code != 0:
            raise GitError(f'ls-remote failed: {err.strip()[-500:]}')
        default = None
        heads: dict[str, str | None] = dict.fromkeys(wanted)
        head_sha = None
        for line in out.splitlines():
            value, _, ref = line.partition('\t')
            if value.startswith('ref: refs/heads/') and ref == 'HEAD':
                default = value.removeprefix('ref: refs/heads/')
            elif ref == 'HEAD':
                head_sha = value
            elif ref.startswith('refs/heads/'):
                heads[ref.removeprefix('refs/heads/')] = value
        if default is not None:
            heads[default] = head_sha
        return default, heads

    def _agent(
        self, repository: pathlib.Path, argv: list[str], **kwargs: typing.Any
    ) -> subprocess.Popen[typing.Any]:
        """Start ``argv`` in ``repository`` as ``agent``, with no
        credential in its environment."""
        if not self.as_agent:
            return subprocess.Popen(  # noqa: S603
                argv, cwd=repository, env=_AGENT_ENV, **kwargs
            )
        return privilege.popen_agent(
            str(repository), argv, 'swarm-git', env=_AGENT_ENV, **kwargs
        )

    async def export(self, repository: pathlib.Path, commit: str) -> None:
        """Copy ``commit`` and its history from the workspace into the
        export repository, with the shallow boundary of the workspace
        clone. Only the commits after the last export are packed; when
        the workspace does not have that commit, all of them."""
        dest = await self._repository()
        shallow = self._agent(
            repository,
            [
                '/bin/sh',
                '-c',
                'cat "$(git rev-parse --git-path shallow)" 2>/dev/null;'
                ' exit 0',
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
        )
        try:
            boundary, _ = await asyncio.to_thread(
                shallow.communicate, None, GIT_TIMEOUT
            )
        except subprocess.TimeoutExpired:
            shallow.kill()
            await asyncio.to_thread(shallow.communicate)
            raise GitError('the shallow boundary read timed out') from None
        lines = [
            line for line in boundary.decode().split() if _SHA.fullmatch(line)
        ]
        if lines:
            (dest / 'shallow').write_text(''.join(f'{x}\n' for x in lines))
        try:
            await self._pack(repository, dest, commit, self.exported)
        except GitError:
            if self.exported is None:
                raise
            await self._pack(repository, dest, commit, None)
        code, _, _ = await self._run(
            ['-C', str(dest), 'cat-file', '-e', f'{commit}^{{commit}}']
        )
        if code != 0:
            raise GitError('the commit is not in the export')
        self.exported = commit

    async def _pack(
        self,
        repository: pathlib.Path,
        dest: pathlib.Path,
        commit: str,
        exclude: str | None,
    ) -> None:
        """Pack ``commit`` (not ``exclude``) as ``agent``; index it."""
        pack = self._agent(
            repository,
            ['git', 'pack-objects', '--revs', '--stdout', '-q'],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        assert pack.stdin is not None and pack.stdout is not None  # noqa: S101
        # Blocking starts: Popen returns at once, the wait is in a thread.
        try:
            index = subprocess.Popen(  # noqa: S603, ASYNC220
                [
                    *self._git(credential=False),
                    '-C',
                    str(dest),
                    'index-pack',
                    '--stdin',
                ],
                stdin=pack.stdout,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                env=self.env,
            )
        except OSError:
            pack.kill()
            pack.stdin.close()
            pack.stdout.close()
            await asyncio.to_thread(pack.wait)
            raise
        pack.stdout.close()
        revisions = f'{commit}\n' + (f'^{exclude}\n' if exclude else '')
        pack.stdin.write(revisions.encode())
        pack.stdin.close()

        def wait() -> tuple[int, int, bytes]:
            _, index_err = index.communicate(timeout=GIT_TIMEOUT)
            return pack.wait(timeout=GIT_TIMEOUT), index.returncode, index_err

        try:
            packed, indexed, index_err = await asyncio.to_thread(wait)
        except subprocess.TimeoutExpired:
            pack.kill()
            index.kill()
            raise GitError('the export timed out') from None
        if packed != 0 or indexed != 0:
            detail = index_err.decode(errors='replace')[-500:]
            raise GitError(f'the export failed: {detail}')

    async def _is_ancestor(
        self, dest: pathlib.Path, ancestor: str | None, commit: str
    ) -> bool:
        if ancestor is None:
            return False
        code, _, _ = await self._run(
            ['-C', str(dest), 'merge-base', '--is-ancestor', ancestor, commit]
        )
        return code == 0

    async def prepare(
        self,
        repository: pathlib.Path,
        commit: str,
        expected: str | None,
        *,
        fast_forward: bool = False,
    ) -> None:
        """Export ``commit`` before its push. With ``fast_forward``,
        ``commit`` must have ``expected`` in its history.

        Raises:
            Conflict: It is not a fast-forward.
            GitError: The export failed.

        """
        await self.export(repository, commit)
        if fast_forward and not await self._is_ancestor(
            await self._repository(), expected, commit
        ):
            raise Conflict(f'{commit} is not a fast-forward of {expected}')

    async def push(
        self,
        url: str,
        branch: str,
        commit: str | None,
        expected: str | None,
        token: str | None,
    ) -> None:
        """Push ``commit`` (exported with :meth:`prepare`) to ``branch``,
        or delete the branch (``commit`` ``None``), with ``expected`` as
        the lease (``None``: the branch must not exist).

        Raises:
            Conflict: The remote refused it.
            GitError: The push failed for another reason.

        """
        dest = await self._repository()
        code, out, err = await self._run(
            [
                '-C',
                str(dest),
                'push',
                '--porcelain',
                f'--force-with-lease=refs/heads/{branch}:{expected or ""}',
                '--',
                url,
                f'{commit or ""}:refs/heads/{branch}',
            ],
            token,
        )
        if code == 0:
            return
        if any(line.startswith('!') for line in out.splitlines()):
            raise Conflict(out.strip()[-500:])
        raise GitError(f'push failed: {err.strip()[-500:]}')


class Broker:
    """The HTTP server of one task on a unix socket."""

    def __init__(  # noqa: PLR0913 - keyword-only inputs
        self,
        scope: Scope,
        owner: Owner,
        git: Git,
        http: httpx.AsyncClient,
        *,
        github_api_url: str,
        imbi_url: str,
        remote_url: str | None = None,
        heads: dict[str, str | None] | None = None,
        workspace: pathlib.Path | None = None,
    ) -> None:
        self.scope = scope
        self.owner = owner
        self.git = git
        self.http = http
        self.github_api_url = github_api_url.rstrip('/')
        self.imbi_url = imbi_url.rstrip('/')
        self.remote_url = remote_url
        #: The last recorded head of each branch in the scope.
        self.heads: dict[str, str | None] = heads or {}
        #: The parent of the engine's working directories.
        self.workspace = workspace
        #: One push or delete at a time: the lease is the last head.
        self.git_lock = asyncio.Lock()

    async def serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        """Serve the requests of one connection (keep-alive)."""
        try:
            while request := await _read_request(reader):
                status, headers, body = await self.reply(*request)
                head = [f'HTTP/1.1 {status} -']
                head += [f'{k}: {v}' for k, v in headers.items()]
                # A HEAD or 204 response has no body and no length.
                if request[0] == 'HEAD' or status == 204:  # noqa: PLR2004
                    body = b''
                else:
                    head.append(f'content-length: {len(body)}')
                writer.write(
                    ('\r\n'.join(head) + '\r\n\r\n').encode('latin-1')
                )
                writer.write(body)
                await writer.drain()
        except (
            ConnectionError,
            asyncio.IncompleteReadError,
            ValueError,
        ) as err:
            LOGGER.debug('Broker connection ended: %s', err)
        finally:
            writer.close()

    async def reply(  # noqa: PLR0911 - one return for each route
        self, method: str, target: str, headers: dict[str, str], body: bytes
    ) -> Reply:
        """Answer one request. Never raises."""
        split = urllib.parse.urlsplit(target)
        service, _, rest = split.path.lstrip('/').partition('/')
        path = '/' + rest
        try:
            match service:
                case 'github':
                    return await self.github(
                        method, path, split.query, headers, body
                    )
                case 'imbi':
                    return await self.imbi(
                        method, path, split.query, headers, body
                    )
                case 'jira':
                    return _refused(
                        501,
                        'jira_not_available',
                        'Jira actions need the Jira plugin of Imbi, which '
                        'is not available yet',
                    )
                case 'git' if method == 'POST':
                    return await self.git_operation(
                        path, json.loads(body or b'{}')
                    )
                case 'swarm':
                    return await self.channel(method, path, body)
                case _:
                    return _refused(
                        404, 'not_found', f'No route {method} {split.path}'
                    )
        except Conflict as err:
            return _refused(409, 'conflict', str(err))
        except (json.JSONDecodeError, KeyError, TypeError) as err:
            return _refused(400, 'invalid_request', str(err))
        except Exception as err:
            # Only the type: a message can hold a response body.
            LOGGER.exception('Broker request %s %s failed', method, split.path)
            return _refused(502, 'broker_error', type(err).__name__)

    async def _write(
        self, service: str, method: str, path: str
    ) -> Reply | None:
        """The dry-run answer of a write, or ``None`` after the write is
        recorded."""
        if method in READ_METHODS:
            return None
        if self.scope.dry_run:
            return _WOULD_WRITE
        await self.owner.record_write(
            write_kind(service, method, path), f'{method} {path}'[:1000]
        )
        return None

    async def github(  # noqa: PLR0911 - one return for each refusal
        self,
        method: str,
        path: str,
        query: str,
        headers: dict[str, str],
        body: bytes,
    ) -> Reply:
        purpose = github_purpose(method, path, self.scope)
        if purpose is None:
            return _refused(
                403,
                'route_not_allowed',
                f'{method} {path} is not in the scope',
            )
        if method == 'PATCH' and not self._declared(body):
            return _refused(
                403,
                'attribute_not_allowed',
                'The definition does not declare each repository attribute',
            )
        if method == 'PUT' and body not in {b'', b'{}'}:
            # sync_environments sends no settings: a body could remove
            # the reviewers or the branch policy of an environment.
            return _refused(
                403,
                'environment_settings_not_allowed',
                'An environment PUT has no settings',
            )
        if (early := await self._write('github', method, path)) is not None:
            return early
        repository = None
        if self.scope.planner:
            # One token for each installation: a GitHub App installation
            # is for one owner (organization).
            match = _REPOSITORY.fullmatch(path)
            if match is None:
                return _refused(
                    403,
                    'route_not_allowed',
                    'A planner request names its repository: /repos/<owner>',
                )
            repository = f'{match["owner"]}/{match["name"]}'

        url = f'{self.github_api_url}{path}' + (f'?{query}' if query else '')
        token = await self.owner.github_token(purpose, repository=repository)
        response = await self._send(method, url, headers, body, token)
        if response.status_code == 401:  # noqa: PLR2004
            token = await self.owner.github_token(
                purpose, failed=token, repository=repository
            )
            response = await self._send(method, url, headers, body, token)
        if (
            path.startswith('/repositories/')
            and not self.scope.planner
            and response.is_success
            and str(response.json().get('full_name', '')).lower()
            != self.scope.repository
        ):
            return _refused(
                403, 'route_not_allowed', 'Not the repository of the task'
            )
        return _response(response)

    def _declared(self, body: bytes) -> bool:
        """Whether a repository ``PATCH`` sets only declared attributes,
        each to a declared value. An attribute with a templated value
        in the definition is checked by its key only."""
        attributes = json.loads(body or b'{}')
        if not isinstance(attributes, dict):
            return False
        declared = self.scope.repository_attributes
        for key, value in typing.cast('Body', attributes).items():
            if key not in declared:
                return False
            values = declared[key]
            if values is not None and json_value(value) not in values:
                return False
        return True

    async def imbi(
        self,
        method: str,
        path: str,
        query: str,
        headers: dict[str, str],
        body: bytes,
    ) -> Reply:
        if not imbi_allowed(method, path, self.scope):
            return _refused(
                403,
                'route_not_allowed',
                f'{method} {path} is not in the scope',
            )
        if (early := await self._write('imbi', method, path)) is not None:
            return early
        url = (
            self.imbi_url
            + path.removeprefix('/api')
            + (f'?{query}' if query else '')
        )
        response = await self._send(
            method, url, headers, body, self.owner.imbi_token(), follow=False
        )
        return _response(response)

    async def _send(  # noqa: PLR0913
        self,
        method: str,
        url: str,
        headers: dict[str, str],
        body: bytes,
        token: str,
        *,
        follow: bool | None = None,
    ) -> httpx.Response:
        sent = {k: v for k, v in headers.items() if k in _FORWARDED}
        sent['authorization'] = f'Bearer {token}'
        # httpx drops the authorization header on a redirect to another
        # origin (the job logs redirect to blob storage).
        return await self.http.request(
            method,
            url,
            headers=sent,
            content=body or None,
            follow_redirects=method in READ_METHODS
            if follow is None
            else follow,
        )

    async def git_operation(  # noqa: PLR0911 - one return for each rule
        self, path: str, body: Body
    ) -> Reply:
        if self.scope.planner or self.remote_url is None:
            return _refused(403, 'route_not_allowed', 'No push in this task')
        branch = str(body['branch'])
        if branch not in self.scope.branches:
            return _refused(
                403, 'branch_not_allowed', f'{branch} is not in the scope'
            )
        commit = None
        repository = None
        if path == '/push':
            commit = str(body['commit'])
            repository = pathlib.PurePosixPath(str(body['repository']))
            if (
                not _SHA.fullmatch(commit)
                or self.workspace is None
                or '..' in repository.parts
                or not repository.is_relative_to(self.workspace)
            ):
                return _refused(400, 'invalid_request', 'Invalid push')
        elif path != '/delete-branch':
            return _refused(404, 'not_found', f'No route POST /git{path}')
        elif branch == self.scope.default_branch:
            return _refused(
                403, 'branch_not_allowed', 'No delete of the default branch'
            )
        if self.scope.dry_run:
            return _WOULD_WRITE
        async with self.git_lock:
            return await self._git(branch, commit, repository)

    async def _git(
        self,
        branch: str,
        commit: str | None,
        repository: pathlib.PurePosixPath | None,
    ) -> Reply:
        assert self.remote_url is not None  # noqa: S101 - checked
        if branch not in self.heads:
            raise Conflict(f'No recorded head for {branch}')
        expected = self.heads[branch]
        token = await self.owner.github_token('swarm_write')
        _, remote = await self.git.remote_heads(
            self.remote_url, [branch], token
        )
        if remote.get(branch) != expected:
            # An earlier recorded head is not sufficient: a person can
            # reset the branch to it.
            raise Conflict(
                f'{branch} is at {remote.get(branch)}, not at the recorded '
                f'head {expected}'
            )
        if commit is None and expected is None:
            return _json(200, {'deleted': False})
        if commit is not None and repository is not None:
            # Before the record: a refused push leaves no write.
            await self.git.prepare(
                pathlib.Path(repository),
                commit,
                expected,
                fast_forward=branch == self.scope.default_branch,
            )
        await self.owner.record_write(
            'push' if commit else 'branch_delete', branch
        )
        await self.git.push(
            self.remote_url,
            branch,
            commit,
            expected,
            token,
        )
        self.heads[branch] = commit
        try:
            await self.owner.record_head(
                branch, commit, 'push' if commit else 'delete'
            )
        except Exception as err:  # noqa: BLE001 - the push is done
            # The next attempt then sees a head that is not the recorded
            # one, which is a conflict: the safe side.
            LOGGER.warning(
                'Head of %s not recorded: %s', branch, type(err).__name__
            )
        return _json(200, {'branch': branch, 'head': commit})

    async def channel(  # noqa: PLR0911 - one return for each route
        self, method: str, path: str, body: bytes
    ) -> Reply:
        """The ``/swarm/`` routes of the engine process."""
        match method, path:
            case 'GET', '/spec':
                return _json(200, self.owner.spec())
            case 'GET', '/cancel':
                return _json(200, {'cancel': self.owner.cancelled()})
            case 'POST', '/events':
                await self.owner.take_events(json.loads(body))
                return _json(200, {})
            case 'POST', '/candidates' if self.scope.planner:
                ids = [str(i) for i in json.loads(body)['project_ids']]
                await self.owner.set_candidates(ids)
                return _json(200, {})
            case 'POST', '/result':
                self.owner.set_result(json.loads(body))
                return _json(200, {})
            case 'POST', '/session' if not self.scope.planner:
                reply = await self.owner.run_session(json.loads(body))
                return _json(200, reply)
            case _:
                return _refused(
                    404, 'not_found', f'No route {method} /swarm{path}'
                )


def _response(response: httpx.Response) -> Reply:
    headers = {
        k: response.headers[k] for k in _RETURNED if k in response.headers
    }
    return response.status_code, headers, response.content


async def _read_request(
    reader: asyncio.StreamReader,
) -> tuple[str, str, dict[str, str], bytes] | None:
    """One request, or ``None`` at the end of the connection.

    Raises:
        ValueError: The request is not one that httpx sends.

    """
    line = await reader.readline()
    if not line:
        return None
    method, target, _ = line.decode('latin-1').split(' ', 2)
    headers: dict[str, str] = {}
    while (header := await reader.readline()) not in {b'\r\n', b'\n', b''}:
        name, _, value = header.decode('latin-1').partition(':')
        headers[name.strip().lower()] = value.strip()
    if 'chunked' in headers.get('transfer-encoding', ''):
        raise ValueError('chunked requests are not supported')
    length = int(headers.get('content-length') or 0)
    if length > BODY_LIMIT:
        raise ValueError('request too large')
    body = await reader.readexactly(length) if length else b''
    return method, target, headers, body


@contextlib.asynccontextmanager
async def listen(
    path: pathlib.Path, broker: Broker, *, as_agent: bool = True
) -> abc.AsyncGenerator[asyncio.Server]:
    """Serve ``broker`` on the unix socket ``path``. The socket is made
    as ``agent`` in a directory of ``agent``, so the engine can connect."""
    import socket  # noqa: PLC0415

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        if as_agent:
            with privilege.effective(privilege.AGENT):
                sock.bind(str(path))
        else:
            sock.bind(str(path))
    except OSError:
        sock.close()
        raise
    # No cleanup_socket: it does os.stat on the path as root, and root has
    # no CAP_DAC_OVERRIDE to search the 0700 directory of agent. The task
    # directory removal deletes the socket file.
    server = await asyncio.start_unix_server(
        broker.serve, sock=sock, cleanup_socket=False
    )
    try:
        yield server
    finally:
        server.close()
        # An idle keep-alive connection blocks wait_closed: close it.
        server.close_clients()
        await server.wait_closed()
