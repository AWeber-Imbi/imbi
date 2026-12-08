"""A task of a swarm run (ADR 0029, "The swarm engine in the harness").

:class:`SwarmRun` keeps the session, the heartbeat, the pause and
cancel control, the workspace and clone, the model key and model proxy,
the event recorder, and the redactor of :class:`task.TaskRun`. It
replaces the work step: it starts the broker
(:mod:`imbi.harness.swarm_broker`) and runs the engine
(:mod:`imbi.harness.swarm_engine`) as one long command of the executor,
as ``agent``. A stop of the task stops the command.

Two kinds of ticket have the origin kind ``swarm_run``:

- The planner (``swarm_planner``) runs the selection. It gets the read
  operations only. It sends the candidates to imbi-api before the
  GitHub checks, then one selection row for each candidate.
- A project run (``swarm``) runs the definition for one project and
  ends with its result as the structured output. With the run option
  ``keep_workspace_on_failure``, a project run that fails in an action
  uploads its workspace archive. A ``resume`` attempt downloads the
  archive of the attempt that it resumes, and the engine continues at
  the failed action; a ``rerun_followup`` attempt runs the followup
  stage on the pull request in a new clone.
"""

import asyncio
import collections
import dataclasses
import datetime
import logging
import pathlib
import re
import shlex
import sys
import typing

import claude_agent_sdk as sdk
import httpx
import jsonschema.exceptions
import jsonschema.validators
import referencing

import imbi.swarm
from imbi.harness import (
    api,
    credential,
    executor,
    ipc,
    outbound,
    privilege,
    proxy,
    relay,
    swarm_broker,
    swarm_engine,
    task,
)
from imbi.swarm import workspace
from imbi.swarm.models.configuration import github_api

if typing.TYPE_CHECKING:
    from collections import abc

LOGGER = logging.getLogger(__name__)

type Body = dict[str, typing.Any]

#: The origin kind of the tickets of a swarm run (imbi-api).
ORIGIN_KIND = 'swarm_run'
PLANNER = 'swarm_planner'
#: The most selection rows in one post (imbi-api ``MAX_ROWS``).
ROWS_PER_POST = 500
PATCH_LIMIT = swarm_engine.PATCH_LIMIT
#: The time that the engine gets to stop at its next cancel check
#: before the runner stops the command.
CANCEL_GRACE = 120.0
#: How often the events of the engine go to imbi-api.
FLUSH_SECONDS = 5.0
_POSSIBLE_WRITES = frozenset({'shell', 'callable'})
#: In the ``tmp`` directory of the task: the archive that a resume
#: starts from, and the archive of a failed run.
RESUME_ARCHIVE = 'resume.tar.gz'
KEPT_ARCHIVE = 'kept.tar.gz'
#: The MCP server of the engine's own tools, by the role of a session.
#: The names are fixed: the engine prompts name its tools.
SESSION_SERVERS = {'agent': 'agent_tools', 'jira': 'jira_tools'}
#: The name of an own tool of the engine: no ``__``, so that its CLI name
#: cannot take the name of another server's tool.
_OWN_TOOL = re.compile(r'(?!.*__)[A-Za-z0-9_-]{1,64}')


def _local_refs(value: typing.Any) -> bool:
    """Whether each ``$ref`` in ``value`` is in the same document (it
    starts with ``#``): the validation of a call must not fetch a URL."""
    if isinstance(value, list):
        items = typing.cast('abc.Iterable[typing.Any]', value)
        return all(_local_refs(item) for item in items)
    if not isinstance(value, dict):
        return True
    fields = typing.cast('Body', value)
    ref = fields.get('$ref', '#')
    if not (isinstance(ref, str) and ref.startswith('#')):
        return False
    return all(_local_refs(item) for item in fields.values())


def _valid_schema(schema: typing.Any) -> bool:
    """Whether ``schema`` (the input schema of an own tool of the
    engine) is a valid JSON schema with local references only."""
    if not isinstance(schema, dict) or not _local_refs(schema):
        return False
    checked = typing.cast('Body', schema)
    try:
        jsonschema.validators.validator_for(checked).check_schema(checked)
    except jsonschema.exceptions.SchemaError:
        return False
    return True


def is_swarm(claim: Body) -> bool:
    """Whether a claim is a task of a swarm run."""
    origin: Body = claim['task'].get('origin') or {}
    return origin.get('kind') == ORIGIN_KIND


def _writes(project_run: Body) -> Body:
    """The branch heads that a push or a delete recorded. A clone of a
    later pod of the same attempt can add other heads."""
    heads: Body = project_run.get('branch_heads') or {}
    return {
        name: head
        for name, head in heads.items()
        if head.get('by') in {'push', 'delete'}
    }


def outcome(result: Body) -> tuple[tuple[str, str | None], Body]:
    """The ticket outcome and the structured output of a project run
    result (``imbi.swarm.models.ProjectRunResult``)."""
    state = str(result.get('state'))
    kind = result.get('outcome')
    output: Body = {
        'result': state,
        'pull_request_url': result.get('pull_request_url'),
        'pull_request_number': result.get('pull_request_number'),
        'pushed_commit': result.get('pushed_commit'),
        'no_change': kind == 'no_change',
        'detail': swarm_engine.cut_text(
            result.get('error') or result.get('diff_stat')
        ),
    }
    if kind == 'dry_run':
        patch = swarm_engine.cut_patch(str(result.get('patch') or ''))
        stat = swarm_engine.cut_text(result.get('diff_stat'))
        output |= {'patch': patch, 'diff_stat': stat}
    match state:
        case 'succeeded' if kind == 'no_change':
            # imbi-api refuses an outcome other than done_acted with no
            # reason: the ticket then stays open and runs again (#1262).
            return ('done_nothing_to_act_on', 'no_change'), output
        case 'succeeded':
            return ('done_acted', None), output
        case 'skipped':
            return ('done_nothing_to_act_on', 'conditions_not_met'), output
        case 'conflict':
            return ('failed_external', 'branch_conflict'), output
        case 'cancelled':
            # A cancel closes the session as cancelled_by_human.
            return ('failed_external', 'cancelled'), {}
        case _:
            output['result'] = 'failed'
            return ('failed_external', 'swarm_failed'), output


async def _all[T](
    first: abc.Awaitable[None] | None,
    second: abc.Awaitable[None],
    last: abc.Awaitable[T],
) -> T:
    """Run the steps together; when all are done, raise the first
    failure, else return the result of ``last``."""
    results = await asyncio.gather(
        *(step for step in (first, second) if step is not None),
        last,
        return_exceptions=True,
    )
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return typing.cast('T', results[-1])


def _github_actions(definition: Body) -> list[Body]:
    return [
        action
        for action in api.items(definition, 'actions')
        if action.get('type') == 'github'
    ]


def push_branches(
    definition: Body, branch: str, default: str | None
) -> tuple[frozenset[str], str | None]:
    """The branches that a project run can push to, and the default
    branch when it is one of them. Only a definition with
    ``create_pull_request = false`` pushes to the default branch: its
    activator held ``swarm:push_default_branch`` (imbi-api)."""
    github: Body = definition.get('github') or {}
    if default and github.get('create_pull_request') is False:
        return frozenset({branch, default}), default
    return frozenset({branch}), None


def repository_attributes(
    definition: Body,
) -> dict[str, frozenset[str] | None]:
    """The repository attributes that the ``update_repository`` actions
    set: each with its declared values (as JSON), merged across the
    actions. ``None``: a value is a template, so only the key is known
    before the run."""
    found: dict[str, set[str] | None] = {}
    for action in _github_actions(definition):
        if action.get('command') != 'update_repository':
            continue
        attributes: Body = action.get('attributes') or {}
        for key, value in attributes.items():
            encoded = swarm_broker.json_value(value)
            values = found.setdefault(key, set())
            if any(marker in encoded for marker in ('{{', '{%', '{#')):
                found[key] = None
            elif values is not None:
                values.add(encoded)
    return {
        key: None if values is None else frozenset(values)
        for key, values in found.items()
    }


def selection_rows(selection: Body) -> list[Body]:
    """The selection rows of ``imbi.swarm.models.Selection``."""
    selected: list[Body] = api.items(selection, 'selected')
    skipped: list[Body] = api.items(selection, 'not_selected')
    rows: list[Body] = [
        {'project_id': str(project['id']), 'selected': True}
        for project in selected
    ]
    rows += [
        {
            'project_id': str(item['project']['id']),
            'selected': False,
            'reason': item['reason'],
            'detail': (
                str(item['detail'])[:4000] if item.get('detail') else None
            ),
        }
        for item in skipped
    ]
    return rows


class BrokerTransport(httpx.AsyncBaseTransport):
    """The transport of the broker: through the egress proxy unless
    ``NO_PROXY`` names the host (imbi-api, loopback, CIDR destinations),
    as :class:`outbound.Transport` does. The proxy takes only
    ``CONNECT``, so a plain ``http://`` request through it gets ``405``.
    """

    def __init__(self, proxy_env: typing.Mapping[str, str]) -> None:
        verify = outbound.ssl_context()
        proxy = proxy_env.get('HTTPS_PROXY')
        self.no_proxy = proxy_env.get('NO_PROXY', '')
        self.direct = httpx.AsyncHTTPTransport(verify=verify)
        self.proxied = (
            httpx.AsyncHTTPTransport(verify=verify, proxy=proxy)
            if proxy
            else None
        )

    async def handle_async_request(
        self, request: httpx.Request
    ) -> httpx.Response:
        transport = self.proxied
        if transport is None or outbound.bypasses(
            request.url.host, self.no_proxy
        ):
            transport = self.direct
        return await transport.handle_async_request(request)

    async def aclose(self) -> None:
        await self.direct.aclose()
        if self.proxied is not None:
            await self.proxied.aclose()


class SwarmRun(task.TaskRun):
    """Run the engine of one swarm ticket."""

    def __init__(self, *args: typing.Any, **kwargs: typing.Any) -> None:
        super().__init__(*args, **kwargs)
        #: ``GET .../swarm`` of imbi-api.
        self.ticket: Body = {}
        self.engine_spec: Body = {}
        #: The body of ``POST /swarm/result``.
        self.engine_result: Body | None = None
        self.engine: asyncio.Task[ipc.Message] | None = None
        #: By purpose and repository owner (the planner has one token
        #: for each owner; a project run has the owner ``None``).
        self.tokens: dict[tuple[str, str | None], credential.Refresher] = {}
        #: One lock for each token key: a new owner's token does not
        #: wait for another owner's.
        self.token_locks: collections.defaultdict[
            tuple[str, str | None], asyncio.Lock
        ] = collections.defaultdict(asyncio.Lock)
        self.cancel_timer: asyncio.TimerHandle | None = None
        self.proxy_url = ''
        #: One Claude Code session of the engine at a time.
        self.session_lock = asyncio.Lock()
        #: The request of the session that runs (``POST /swarm/session``).
        self.session: Body = {}
        #: The CLI names of the engine's own tools in that session.
        self.own_tools: frozenset[str] = frozenset()
        #: The calls of the engine's own tools in that session.
        self.captured: list[Body] = []

    @property
    def planner(self) -> bool:
        return self.ticket.get('kind') == PLANNER

    # --- Work ---------------------------------------------------------

    async def _outcome(self) -> tuple[str, str | None]:
        self.check_prompt()
        self.ticket = await self.api.swarm()
        return await self._run_engine()

    def instructions(self, budget: int = task.PROMPT_BYTES) -> str:  # noqa: ARG002
        """None: the harness rules name tools of the task session, and
        the engine has its own tools and instructions."""
        return ''

    def tools(self) -> tuple[list[str], list[str]]:
        """The tools of the task session with the own tools of the
        engine in place of the harness tools (``mcp__imbi__*``): the
        engine decides the outcome itself."""
        allowed, denied = super().tools()
        return [
            *(t for t in allowed if t not in task.IMBI_TOOLS),
            *sorted(self.own_tools),
        ], denied

    async def _run_engine(self) -> tuple[str, str | None]:
        definition: Body = self.ticket.get('definition') or {}
        options: Body = self.ticket.get('options') or {}
        repositories: list[Body] = api.items(self.bundle, 'repositories')
        repository = None if self.planner else next(iter(repositories), None)
        git_settings: Body = definition.get('git') or {}
        clone = bool(git_settings.get('clone', True))
        if not self.planner and repository is None and clone:
            raise task.Failed('project_repository_missing')
        project_id = None if self.planner else self._project_id()
        await self.probe_egress()
        mirror = None
        if repository is not None and clone:
            mirror = self._repo_dirs()[0]
        git = swarm_broker.Git(self.proxy_env, task.SHARED_TMP)
        remote = heads = None
        branches: frozenset[str] = frozenset()
        default_branch: str | None = None
        if repository is not None:
            remote = str(repository['url'])
            branch = f'imbi-automations/{self.ticket["swarm_slug"]}'
            # Read the heads before the mirror clone: a branch that moves
            # after the read then fails the push lease (409), and its new
            # commits are not overwritten.
            default, heads = await self._clone_heads(git, remote, branch)
            branches, default_branch = push_branches(
                definition, branch, default
            )
        # The executor runs one clone at a time; the token requests of
        # the three overlap.
        source_dir = await _all(
            self._mirror(str(repository['url']), mirror)
            if repository is not None and mirror is not None
            else None,
            self.load_plugins(),
            self._source(),
        )
        home = self.layout.make_task(str(self.task['id']))
        project_run: Body = self.ticket.get('project_run') or {}
        archive = None
        if project_run.get('mode') == 'resume':
            archive = home / 'tmp' / RESUME_ARCHIVE
            await self._download(project_run, archive)
        proxy_url = self.proxy_url = await self.start_model_proxy()
        if not self.planner:
            # The planner runs no Claude Code session.
            await self.start_relay()
            await self.start_plugin_relays()
        host = self._github_host(repository)
        scope = swarm_broker.Scope(
            organization=str(self.claim['organization_slug']),
            planner=self.planner,
            dry_run=bool(options.get('dry_run')),
            project_id=project_id,
            repository=str(repository['name']).lower() if repository else None,
            branches=branches,
            environments=any(
                action.get('command') == 'sync_environments'
                for action in _github_actions(definition)
            ),
            default_branch=default_branch,
            repository_attributes=repository_attributes(definition),
        )
        async with httpx.AsyncClient(
            timeout=120.0, transport=BrokerTransport(self.proxy_env)
        ) as http:
            broker = swarm_broker.Broker(
                scope,
                self,
                git,
                http,
                github_api_url=github_api(host),
                imbi_url=str(self.api.client.http.base_url),
                remote_url=remote,
                heads=heads,
                workspace=home / 'tmp',
            )
            self.engine_spec = self._spec(
                home,
                proxy_url,
                host,
                definition,
                source_dir,
                project_id,
                mirror,
                archive,
            )
            socket = home / 'broker.sock'
            try:
                async with swarm_broker.listen(socket, broker):
                    reply = await self._engine(home, socket, options)
            finally:
                git.close()
        return await self._finish(reply)

    async def _mirror(self, url: str, dest: pathlib.Path) -> None:
        """Clone the task repository bare, with a ``workspace_checkout``
        token. The engine clones from it, as it holds no credential."""
        with privilege.effective(privilege.AGENT):
            dest.parent.mkdir(mode=0o700, exist_ok=True)
        binding = self.config.get('github_app_binding')
        secret = None
        if binding:
            secret = await self.setup_secret(
                str(binding), 'workspace_checkout'
            )
            if secret is None:
                raise task.Failed('workspace_checkout_refused')
        if not await self.clone(url, dest, None, secret, bare=True):
            raise task.Failed('workspace_checkout_failed')

    def _github_host(self, repository: Body | None) -> str:
        """The GitHub host: of the task repository, else (the planner)
        of the agent's GitHub App binding."""
        host = (
            repository['host']
            if repository
            else self.bundle.get('github_host')
        )
        if not host:
            raise task.Failed('github_app_binding_missing')
        return str(host)

    async def _download(self, project_run: Body, path: pathlib.Path) -> None:
        """Write the archive that a resume starts from to a file of
        ``agent``. Refuse an archive of another format or swarm version,
        or one whose branch heads are not the recorded heads."""
        manifest: Body = project_run.get('archive') or {}
        if manifest.get('format') != workspace.FORMAT:
            raise task.Failed('workspace_format')
        if manifest.get('swarm_version') != self.ticket.get('version'):
            raise task.Failed('workspace_swarm_version')
        if _writes(manifest) != _writes(project_run):
            raise task.Failed('workspace_branch_heads')
        with privilege.effective(privilege.AGENT):
            out = path.open('wb')
        try:
            with out:
                digest = await self.api.swarm_workspace(out)
        except api.Refused as error:
            raise task.Failed('workspace_missing') from error
        if digest != manifest.get('sha256'):
            raise task.Failed('workspace_checksum')

    async def _keep(self, resume: Body) -> None:
        """Upload the archive of a run that failed in an action. A
        refused upload does not change the outcome."""
        kept = self.engine_spec.get('keep_workspace')
        if not kept:
            return
        try:
            with privilege.effective(privilege.AGENT):
                # Sync: the euid change is for the whole process. The
                # next ``with`` closes the file.
                archive = pathlib.Path(kept).open('rb')  # noqa: ASYNC230, SIM115
            with archive:
                await self.api.swarm_workspace_upload(
                    archive, resume, imbi.swarm.__version__, workspace.FORMAT
                )
        except (OSError, httpx.HTTPError, api.Refused) as error:
            self.recorder.notice(f'The workspace was not kept: {error}')
            return
        self.recorder.notice(
            'The workspace is kept for 7 days. "Resume" starts again at '
            f'the action {resume.get("action_name")!r}.'
        )

    def _project_id(self) -> str:
        projects: list[Body] = api.items(self.task, 'projects')
        if not projects:
            raise task.Failed('project_missing')
        return str(projects[0]['project_id'])

    async def _source(self) -> str | None:
        """Clone a sourced version at its commit; return the directory
        of its definition. ``None`` for a version that Imbi stores, or a
        source with no URL yet (the files come in the ticket)."""
        source: Body | None = self.ticket.get('source')
        if not source or not source.get('url'):
            return None
        dest = self.layout.plugins / f'{self.task["short_id"]}-swarm-source'
        await self._marketplace(
            {'url': source['url'], 'sha': source['sha']},
            dest,
            self.config.get('github_app_binding'),
        )
        path = task.relative(source.get('path'))
        return str(dest / path)

    async def _clone_heads(
        self, git: swarm_broker.Git, remote: str, branch: str
    ) -> tuple[str | None, dict[str, str | None]]:
        """Read the remote heads at the clone and record each one that
        no earlier attempt recorded with a push or a delete. The heads
        of a push or a delete stay the expected heads across attempts.
        A resume continues the archived workspace, so its clone heads
        also stay: a push cannot replace a head that moved after that
        clone.
        """
        token = await self.github_token('swarm_read')
        default, remote_heads = await git.remote_heads(remote, [branch], token)
        project_run: Body = self.ticket.get('project_run') or {}
        recorded: Body = project_run.get('branch_heads') or {}
        kept = {'push', 'delete'}
        if project_run.get('mode') == 'resume':
            kept.add('clone')
        heads: dict[str, str | None] = {}
        for name, head in remote_heads.items():
            earlier: Body = recorded.get(name) or {}
            if earlier.get('by') in kept:
                heads[name] = earlier.get('head')
                continue
            heads[name] = head
            await self.record_head(name, head, 'clone')
        return default, heads

    def _spec(  # noqa: PLR0913
        self,
        home: pathlib.Path,
        proxy_url: str,
        host: str,
        definition: Body,
        source_dir: str | None,
        project_id: str | None,
        mirror: pathlib.Path | None,
        archive: pathlib.Path | None = None,
    ) -> Body:
        """What the engine process reads from ``GET /swarm/spec``.
        ``archive``: the archive that a resume starts from."""
        settings: Body = self.ticket.get('settings') or {}
        links: Body = settings.get('links') or {}
        imbi: Body = {
            'organization': str(self.claim['organization_slug']),
            **{f'{name}_link': links.get(name) for name in links},
        }
        options: Body = self.ticket.get('options') or {}
        project_run: Body = self.ticket.get('project_run') or {}
        tmp = home / 'tmp'
        keep = not self.planner and options.get('keep_workspace_on_failure')
        return {
            'kind': 'planner' if self.planner else 'project',
            'slug': self.ticket['swarm_slug'],
            'definition': definition,
            'files': self.ticket.get('files') or {},
            'source_dir': source_dir,
            'workflow_dir': str(home / 'workflow'),
            'target': self.ticket.get('target') or {},
            'include_archived': bool(options.get('include_archived')),
            'project_id': project_id,
            'clone_url': mirror.as_uri() if mirror else None,
            'resume': project_run.get('resume'),
            'archive': str(archive) if archive else None,
            'keep_workspace': str(tmp / KEPT_ARCHIVE) if keep else None,
            'configuration': {
                'model': {'base_url': proxy_url, 'model': self.model_id()},
                'imbi': {k: v for k, v in imbi.items() if v},
                'github': {'host': host},
                'git': {
                    k: v
                    for k, v in {
                        'user_name': settings.get('git_user_name'),
                        'user_email': settings.get('git_user_email'),
                    }.items()
                    if v
                },
                'ai_commits': bool(settings.get('ai_commits')),
                'cache_dir': str(home / 'home' / '.cache' / 'imbi-swarm'),
                'workspace_dir': str(tmp),
                'dry_run': bool(options.get('dry_run')),
            },
        }

    async def _engine(
        self, home: pathlib.Path, socket: pathlib.Path, options: Body
    ) -> ipc.Message:
        """Run the engine process in the executor and return its reply.
        A stop of the runner closes the request, which stops it."""
        level = str(options.get('log_level') or 'info')
        command = (
            f'TMPDIR={shlex.quote(str(home / "tmp"))} '
            f'SWARM_LOG_LEVEL={shlex.quote(level)} '
            f'exec {shlex.quote(sys.executable)} -m imbi.harness.swarm_engine '
            f'{shlex.quote(str(socket))}'
        )
        self.engine = asyncio.create_task(
            ipc.call(
                {
                    'op': 'run',
                    'command': command,
                    'cwd': str(home),
                    'home': str(home / 'home'),
                    'timeout_seconds': executor.LONG_COMMAND_TIMEOUT,
                    'context': self.context,
                    'proxy_env': self.proxy_env,
                }
            )
        )
        # A close or cancel that came during the setup applies now.
        self.stop()
        flusher = asyncio.create_task(self._flush_loop())
        try:
            await asyncio.wait([self.engine])
        finally:
            flusher.cancel()
        if self.cancel_timer is not None:
            self.cancel_timer.cancel()
        if self.engine.cancelled():
            return {'error': 'stopped'}
        if (error := self.engine.exception()) is not None:
            raise task.Failed('executor_unavailable') from error
        return self.engine.result()

    async def _flush_loop(self) -> None:
        while True:
            await asyncio.sleep(FLUSH_SECONDS)
            await self.flush()

    async def _finish(self, reply: ipc.Message) -> tuple[str, str | None]:
        result = self.engine_result
        if result is None:
            output = str(reply.get('output') or reply.get('error') or '')
            self.recorder.notice(
                'The swarm engine ended with no result (exit code '
                f'{reply.get("exit_code")}): {output[-4000:]}'
            )
            return 'failed_external', 'swarm_engine_failed'
        if self.planner:
            if 'error' in result:
                self.recorder.notice(
                    f'The selection failed: {result["error"]}'
                )
                return 'failed_external', 'selection_failed'
            rows = selection_rows(result.get('selection') or {})
            for start in range(0, max(len(rows), 1), ROWS_PER_POST):
                await self.api.swarm_selections(
                    rows[start : start + ROWS_PER_POST],
                    done=start + ROWS_PER_POST >= len(rows),
                )
            return 'done_acted', None
        project_result: Body = result.get('result') or {}
        done, structured = outcome(project_result)
        self.structured_output = structured or None
        if detail := project_result.get('error'):
            self.recorder.notice(f'The project run ended: {detail}')
        if resume := project_result.get('resume'):
            await self._keep(resume)
        return done

    def stop(self) -> None:
        """Stop the engine at once when imbi-api closed the task; after
        :data:`CANCEL_GRACE` on a cancel, which the engine sees at its
        next cancel check first. A close or a cancel also interrupts the
        Claude Code session, and no other session starts. So does a
        failure (a pinned plugin did not load)."""
        if self.closed or self.control == 'cancel' or self.failure:
            super().stop()
        if self.engine is None or self.engine.done() or self.loop is None:
            return
        if self.closed:
            self.engine.cancel()
        elif self.control == 'cancel' and self.cancel_timer is None:
            self.cancel_timer = self.loop.call_later(
                CANCEL_GRACE, self.engine.cancel
            )

    # --- Claude Code sessions of the engine -----------------------------

    async def run_session(self, request: Body) -> Body:
        """Run a Claude Code session for the engine with the whole
        configuration of the agent, as a task session (#1419): the same
        options, system prompt of the agent, policy hooks, relays, model
        proxy (its usage counts for the task), and events. The engine's
        own tools (``request['tools']``, on the server of
        ``request['role']``) only record their calls, which the reply
        gives back.

        The model of the session has the same uid as the engine, so it
        can send this request too. Its nested session also runs with the
        policy and the hooks of the agent in the runner, and the request
        cannot change the system prompt of the agent: it gives the model
        nothing more.

        Raises:
            swarm_broker.Conflict: A session runs.

        """
        server = SESSION_SERVERS.get(str(request.get('role')), '')
        tools: list[Body] = api.items(request, 'tools')
        names = {
            f'mcp__{server}__{tool.get("name")}'
            for tool in tools
            if _OWN_TOOL.fullmatch(str(tool.get('name')))
        }
        cwd = pathlib.Path(str(request.get('cwd')))
        if (
            not server
            or len(names) != len(tools)
            or not all(_valid_schema(t.get('input_schema')) for t in tools)
            or any(self._taken(name) for name in names)
            or not cwd.is_absolute()
            or '..' in cwd.parts
            or not cwd.is_relative_to(self.home)
        ):
            return {'error': 'invalid_session'}
        # A nested request from the model of the session must not wait
        # for the session that runs its own tool call.
        if self.session_lock.locked():
            raise swarm_broker.Conflict('A Claude Code session runs')
        async with self.session_lock:
            self.session, self.cwd = request, cwd
            self.own_tools = frozenset(names)
            self.captured, self.result = [], None
            if len(self.system_prompt().encode()) > task.PROMPT_BYTES:
                return {'error': 'system_prompt_too_large'}
            try:
                await asyncio.wait_for(
                    self.run_sdk(self.proxy_url),
                    float(request.get('timeout') or 3600),
                )
            except TimeoutError:
                return {'timed_out': True}
            finally:
                self._end_session()
            result = self.result
            if self.failure or result is None:
                return {'error': self.failure or 'stopped'}
            if result.is_error:
                return {'error': result.result or result.subtype}
            return {'calls': self.captured}

    def _end_session(self) -> None:
        """Clear the state of the SDK client of the session that ended,
        so that the next session of the engine starts clean."""
        self.client, self.reader, self.own_tools = None, None, frozenset()
        self.server_watch = None
        self.background.clear()

    def _taken(self, name: str) -> bool:
        """Whether the CLI tool name ``name`` is a tool of a server of
        the runner: the harness tools, a relay, or a plugin server."""
        servers = [
            'mcp__imbi',
            f'mcp__{relay.SERVER}',
            *(server.prefix for server in self.plugin_relays),
            *self.plugin_servers,
        ]
        return any(
            name == server or name.startswith(f'{server}__')
            for server in servers
        )

    def system_prompt(self) -> str:
        """The system prompt of a session, in the order of a swarm
        ticket: the engine instructions, the system prompt of the agent
        (with the untrusted-data rule), then the workflow prompt."""
        parts = [
            self.session.get('engine_prompt'),
            super().system_prompt(),
            self.session.get('workflow_prompt'),
        ]
        return '\n\n---\n\n'.join(str(part) for part in parts if part)

    def _capture(self, spec: Body) -> sdk.SdkMcpTool[typing.Any]:
        """An own tool of the engine: it records the call. A call that
        its schema refuses gets the error, so the model can call again.
        The engine runs the handler of the tool after the session."""
        name = str(spec['name'])
        schema: Body = spec['input_schema']
        # An empty registry: a reference never fetches a document.
        validator = jsonschema.validators.validator_for(schema)(
            schema, registry=referencing.Registry()
        )

        async def capture(args: Body) -> Body:
            error = typing.cast(
                'jsonschema.exceptions.ValidationError | None',
                jsonschema.exceptions.best_match(  # pyright: ignore[reportUnknownMemberType]
                    validator.iter_errors(args)
                ),
            )
            if error:
                text = f'Error: invalid arguments - {error.message}'
                return {
                    'content': [{'type': 'text', 'text': text}],
                    'is_error': True,
                }
            self.captured.append({'name': name, 'arguments': args})
            return {'content': [{'type': 'text', 'text': 'Submitted.'}]}

        return sdk.SdkMcpTool(
            name, str(spec.get('description') or name), schema, capture
        )

    def harness_servers(self) -> dict[str, sdk.McpServerConfig]:
        """The own tools of the engine in place of the harness tools."""
        server = SESSION_SERVERS[str(self.session['role'])]
        return {
            server: sdk.create_sdk_mcp_server(
                server,
                tools=[
                    self._capture(t) for t in api.items(self.session, 'tools')
                ],
            )
        }

    def options(self, proxy_url: str) -> sdk.ClaudeAgentOptions:
        """The options of a task session: the engine reads the response
        from its own tools, not from a structured output."""
        return dataclasses.replace(
            super().options(proxy_url), output_format=None
        )

    def instruction(self) -> str:
        return str(self.session['prompt'])

    async def _ask_for_outcome(
        self,
        client: sdk.ClaudeSDKClient,  # noqa: ARG002
        result: sdk.ResultMessage,  # noqa: ARG002
    ) -> bool:
        """None: the engine decides the outcome."""
        return False

    async def pre_tool_use(
        self,
        data: sdk.HookInput,
        tool_use_id: str | None,
        context: sdk.HookContext,
    ) -> sdk.HookJSONOutput:
        """The policy of a task session. The engine's own tools of the
        session wait while the ticket is paused, with no other policy.

        A relayed tool that writes (not read only, as the relay lists
        it) is refused in a dry run. Else imbi-api records it as an
        external write before the relay sends it, as the broker does,
        so that a lost runner does not repeat it.
        """
        name = str(typing.cast('Body', data).get('tool_name', ''))
        if name in self.own_tools:
            if self.control == 'pause' and (
                reason := await self.wait_while_paused()
            ):
                return self._refuse(tool_use_id, reason)
            return {}
        write = name in self.recorder.writes
        options: Body = self.ticket.get('options') or {}
        if write and options.get('dry_run'):
            return self._refuse(tool_use_id, 'dry_run_write')
        output = await super().pre_tool_use(data, tool_use_id, context)
        if output or not write:
            return output
        imbi_tool = name.startswith(f'mcp__{relay.SERVER}__')
        try:
            await self.record_write(
                'imbi' if imbi_tool else 'callable', name[:1000]
            )
        except (api.Refused, httpx.HTTPError) as error:
            LOGGER.warning('The write %s was not recorded: %s', name, error)
            return self._refuse(tool_use_id, 'external_write_unrecorded')
        return output

    def _refuse(
        self, tool_use_id: str | None, reason: str
    ) -> sdk.HookJSONOutput:
        """Refuse a tool call and record the decision."""
        if tool_use_id:
            self.recorder.decisions[tool_use_id] = {
                'approval': False,
                'decision': 'deny',
                'reason': reason,
            }
        return {
            'hookSpecificOutput': {
                'hookEventName': 'PreToolUse',
                'permissionDecision': 'deny',
                'permissionDecisionReason': f'Refused by Imbi: {reason}',
            }
        }

    # --- The broker's owner -------------------------------------------

    async def github_token(
        self,
        purpose: str,
        failed: str | None = None,
        repository: str | None = None,
    ) -> str:
        key = (
            purpose,
            repository.partition('/')[0].lower() if repository else None,
        )
        async with self.token_locks[key]:
            refresher = self.tokens.get(key)
            if refresher is None:
                binding = self.config.get('github_app_binding')
                if not binding:
                    raise task.Failed('github_app_binding_missing')
                refresher = credential.Refresher(
                    lambda: self._github_secret(
                        str(binding), purpose, repository
                    ),
                    purpose,
                    self.api.short_id,
                    task.SECRET_ERRORS,
                )
                await refresher.start()
                self.tokens[key] = refresher
                # TaskRun stops it with the other setup secrets.
                self.header_secrets.append(refresher)
                return refresher.credential.value
        if failed is not None:
            await refresher.renew(failed)
        return refresher.credential.value

    async def _github_secret(
        self, binding: str, purpose: str, repository: str | None = None
    ) -> proxy.Credential:
        """A GitHub token. It expires with its resolution, which imbi-api
        revokes then, so the refresher gets a new one before that. The
        runner keeps it, so the executor does not release it."""
        token = await self.secret(
            binding, purpose, purpose, release=False, repository=repository
        )
        cap = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
            seconds=task.RESOLUTION_TTL
        )
        return token._replace(expires_at=min(token.expires_at or cap, cap))

    def imbi_token(self) -> str:
        if not self.api_token:
            raise task.Failed(
                str(self.claim.get('api_token_error') or 'no_api_token')
            )
        return self.api_token

    async def record_write(self, kind: str, target: str) -> None:
        await self.api.swarm_external_write(kind, target)

    async def record_head(
        self, branch: str, head: str | None, by: str
    ) -> None:
        await self.api.swarm_branch_head(branch, head, by)

    def spec(self) -> Body:
        return self.engine_spec

    def cancelled(self) -> bool:
        return self.control == 'cancel' or self.closed

    async def take_events(self, body: Body) -> None:
        """Queue the reporter event of the engine as ``phase.changed``.
        A possible external write is recorded in imbi-api first."""
        reported: Body | None = body.get('event')
        if not reported:
            return
        kind = str(reported.get('kind'))
        data: Body = reported.get('data') or {}
        if kind == 'possible_external_write':
            await self.record_write(
                str(data.get('type'))
                if data.get('type') in _POSSIBLE_WRITES
                else 'shell',
                str(reported.get('action') or 'action')[:1000],
            )
        self.recorder.event(
            'phase.changed',
            {
                'phase': f'swarm.{kind}',
                'action': reported.get('action'),
                'stage': reported.get('stage'),
                **data,
            },
        )

    async def set_candidates(self, project_ids: list[str]) -> None:
        await self.api.swarm_candidates(project_ids)

    def set_result(self, body: Body) -> None:
        self.engine_result = body
