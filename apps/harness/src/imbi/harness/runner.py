"""The runner process (plan sections 4.2, 4.3, and 6.3).

The runner registers with imbi-api, gives the executor its credential,
claims a chain, and runs the claimed task (:class:`task.TaskRun`). The
SDK starts the Claude Code CLI through the ``setpriv`` wrapper
(:data:`task.CLI_WRAPPER`), so the CLI and its tools run as ``agent``.
The in-process ``imbi`` MCP server gives the model ``run_with_secret``:
the runner asks for the resolutions and sends the handles to the
executor. No handle passes through the SDK.

One chain per process (plan section 4.2 step 5): at the end of the
chain the runner kills every ``agent`` process in both containers,
removes the chain workspace, finishes, and exits. It never claims a
second chain. Pod deletion, child tasks, and the tool policy come in
later slices.
"""

import asyncio
import contextlib
import dataclasses
import http
import logging
import os
import pathlib
import shutil
import signal
import time
import typing
import uuid

import httpx

from imbi.harness import (
    api,
    egress,
    ipc,
    kube,
    outbound,
    privilege,
    redact,
    swarm,
    task,
    version,
)

LOGGER = logging.getLogger(__name__)

POOL_CREDENTIAL = '/var/run/secrets/imbi/pool'
CREDENTIALS = '/run/creds'
WORK = pathlib.Path('/work')
CLAIM_WAIT = 20
#: The pause before a new cycle or claim after a failure.
RETRY_SECONDS = 5
#: The time for the shutdown steps after SIGTERM. Less than the pod's
#: terminationGracePeriodSeconds (30), so the fence comes before the
#: SIGKILL.
SHUTDOWN_SECONDS = 20

type Body = api.Body


@dataclasses.dataclass(frozen=True)
class Settings:
    api_url: str
    pool: str
    instance: str
    #: The model when the agent's prompt names none.
    model: str | None
    #: ``apps/mcp`` for the Imbi relay (plan P7); operator
    #: configuration, the in-cluster URL.
    mcp_url: str | None = None
    #: What ends the pod after its chain. ``delete_pod``: the pod deletes
    #: itself and its ReplicaSet starts a clean one (a Deployment).
    #: ``exit``: the process exits 0, so a Job completes (a KEDA
    #: ScaledJob starts the next one).
    end_of_chain: typing.Literal['delete_pod', 'exit'] = 'delete_pod'
    #: With ``exit``: exit when no chain comes in this many seconds, so a
    #: Job that started for work another runner took does not wait
    #: forever. ``None``: wait.
    idle_exit_seconds: int | None = None
    #: The pod is under the egress network policies (PRD 5.3, 5.7):
    #: test them at start and label the pod with the chain's
    #: destinations. Off: the chain gets no destinations.
    egress_enforced: bool = False
    #: An internal ``(host, port)`` that the pod must not reach.
    egress_canary: tuple[str, int] | None = None
    #: ``http://host:port`` of the egress proxy (egress proxy plan 5.3).
    #: ``None``: no proxy.
    egress_proxy_url: str | None = None
    #: The uid of the pod (downward API), for the proxy token.
    pod_uid: str | None = None

    @classmethod
    def from_environment(cls) -> Settings:
        return cls(
            api_url=os.environ['IMBI_API_URL'],
            pool=os.environ.get('IMBI_HARNESS_POOL', 'general'),
            instance=os.environ.get('HOSTNAME', 'runner'),
            model=os.environ.get('IMBI_HARNESS_MODEL') or None,
            mcp_url=os.environ.get('IMBI_HARNESS_MCP_URL') or None,
            end_of_chain=_end_of_chain(),
            idle_exit_seconds=_seconds('IMBI_HARNESS_IDLE_EXIT_SECONDS'),
            egress_enforced=_egress_enforced(),
            egress_canary=_canary(),
            egress_proxy_url=(
                os.environ.get('IMBI_HARNESS_EGRESS_PROXY_URL') or None
            ),
            pod_uid=os.environ.get('POD_UID') or None,
        )


def _end_of_chain() -> typing.Literal['delete_pod', 'exit']:
    """``IMBI_HARNESS_END_OF_CHAIN``; unset is ``delete_pod``."""
    value = os.environ.get('IMBI_HARNESS_END_OF_CHAIN', '').strip()
    if value in ('', 'delete_pod'):
        return 'delete_pod'
    if value == 'exit':
        return 'exit'
    raise SystemExit(
        f'IMBI_HARNESS_END_OF_CHAIN must be delete_pod or exit: {value!r}'
    )


def _egress_enforced() -> bool:
    """``IMBI_HARNESS_EGRESS_ENFORCED``; with it, a canary is required."""
    value = os.environ.get('IMBI_HARNESS_EGRESS_ENFORCED', '').strip()
    if value not in ('', 'true', 'false'):
        raise SystemExit(
            f'IMBI_HARNESS_EGRESS_ENFORCED must be true or false: {value!r}'
        )
    if value == 'true' and _canary() is None:
        raise SystemExit('IMBI_HARNESS_EGRESS_CANARY is required')
    return value == 'true'


def _canary() -> tuple[str, int] | None:
    """``IMBI_HARNESS_EGRESS_CANARY`` as ``host:port``."""
    value = os.environ.get('IMBI_HARNESS_EGRESS_CANARY', '').strip()
    if not value:
        return None
    host, _, port = value.rpartition(':')
    if not host or not port.isdigit():
        raise SystemExit(
            f'IMBI_HARNESS_EGRESS_CANARY must be host:port: {value!r}'
        )
    return host, int(port)


def _seconds(name: str) -> int | None:
    """A whole number of seconds from the environment; empty or 0 is
    ``None``."""
    value = os.environ.get(name, '').strip()
    if not value:
        return None
    if not value.isdigit():
        raise SystemExit(
            f'{name} must be a whole number of seconds: {value!r}'
        )
    return int(value) or None


def _fence(reason: str) -> typing.NoReturn:
    """Stop every agent process and exit (plan section 4.3).

    The executor sees the socket close, stops its children, and
    releases their resolutions.
    """
    LOGGER.error('Fencing: %s', reason)
    privilege.kill_agent()
    os._exit(75)


def _make_writable(top: pathlib.Path) -> None:
    """Give ``agent`` full access to each directory in ``top``, so that
    a directory without write permission does not stop ``rmtree``. Do
    not follow symbolic links."""
    with contextlib.suppress(OSError):
        top.chmod(0o700)
    for root, dirs, _ in os.walk(top):
        for name in dirs:
            path = pathlib.Path(root) / name
            if not path.is_symlink():
                with contextlib.suppress(OSError):
                    path.chmod(0o700)


def _clear_tmp() -> None:
    """Remove the files of the agent from ``/tmp``, so that they do
    not go into the next chain. Do not follow symbolic links. Fence
    when a file of the agent stays."""
    with privilege.effective(privilege.AGENT):
        for path in task.SHARED_TMP.iterdir():
            if path.is_dir() and not path.is_symlink():
                _make_writable(path)
                shutil.rmtree(path, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    path.unlink(missing_ok=True)
    # Root has no CAP_CHOWN, so an entry of root has no agent data.
    left = [p for p in task.SHARED_TMP.iterdir() if p.lstat().st_uid != 0]
    if left:
        _fence(f'Could not clear {task.SHARED_TMP}: {len(left)} left')


class Runner:
    def __init__(
        self,
        settings: Settings,
        pool_credential: tuple[str, str],
        credentials: pathlib.Path,
    ) -> None:
        self.settings = settings
        self.api = api.Api(settings.api_url)
        self.pool_credential = pool_credential
        self.credentials = credentials
        self.runner_id = ''
        self.runner_token = ''
        self.claimed = False
        #: For every event of the chain (plan section 6.6).
        self.redactor = redact.Redactor()
        self.layout: task.Layout | None = None
        #: The task runs of the chain, by short id.
        self.runs: dict[str, asyncio.Task[Body]] = {}
        self.task_runs: list[task.TaskRun] = []
        #: One claimer at a time: a child that one parent claims is in
        #: :attr:`runs` before another parent looks for its own.
        self.claiming = asyncio.Lock()
        #: No chain came in ``idle_exit_seconds``.
        self.idle_expired = False
        #: The egress destinations of the chain (from the root claim).
        self.egress: list[Body] = []
        #: The egress proxy environment of the chain's commands.
        self.proxy_env: dict[str, str] = {}

    async def serve(self) -> None:
        self.remove_old_workspaces()
        if self.settings.egress_enforced and not await self.fresh_pod():
            return
        if self.settings.egress_canary and self.settings.egress_enforced:
            # Before the first claim: no chain on an unenforced pod.
            await egress.self_test(self.settings.egress_canary)
        while not pathlib.Path(ipc.SOCKET_PATH).exists():  # noqa: ASYNC110
            await asyncio.sleep(0.5)
        while True:
            try:
                await self.cycle()
            except (api.Refused, httpx.HTTPError, OSError) as err:
                LOGGER.warning('Runner cycle failed: %s', err)
            if self.claimed or self.idle_expired:
                # One chain per process, also after a failure.
                if self.settings.end_of_chain == 'exit':
                    LOGGER.info('Exiting: the Job is done')
                else:
                    # The ReplicaSet starts a clean pod for the next chain.
                    await kube.delete_own_pod()
                return
            await asyncio.sleep(RETRY_SECONDS)

    async def shutdown(self) -> None:
        """``SIGTERM`` (eviction, node drain): plan section 4.2 step 5
        without the pod deletion, in the grace period.

        Stop every ``agent`` process in both containers (the executor
        releases the resolutions of its commands), close the sessions,
        remove the workspace, and finish: imbi-api fences the chain and
        puts it back in the queue with an ``attempt_marker``. What is
        not done in time, the lease sweep does.
        """
        LOGGER.warning('Stopping: SIGTERM')
        for run in self.runs.values():
            run.cancel()
        privilege.kill_agent()
        with contextlib.suppress(OSError):
            await ipc.call({'op': 'end_chain'})
        for task_run in self.task_runs:
            await task_run.abandon('runner_stopped')
        if self.layout is not None:
            await self.end_chain(self.layout.root)
        if self.runner_id:
            with contextlib.suppress(api.Refused, httpx.HTTPError):
                await self.api.finish(self.runner_id, self.runner_token)

    async def cycle(self) -> None:
        """Register, claim one chain, run it, and finish."""
        token = await self.api.pool_token(*self.pool_credential)
        registered = await self.api.register(
            token, self.settings.pool, self.settings.instance, version
        )
        self.runner_id = str(registered['runner_id'])
        self.runner_token = str(registered['runner_token'])
        self.redactor.add(
            self.pool_credential[1],
            self.runner_token,
            str(registered['executor_token']),
        )
        self._write_credential('runner.token', self.runner_token)
        await ipc.call(
            {
                'op': 'hello',
                'executor_token': registered['executor_token'],
            }
        )
        LOGGER.info('Registered runner %s', self.runner_id)
        heartbeat = asyncio.create_task(
            self.heartbeat(int(registered['lease_seconds']))
        )
        try:
            idle = self.settings.idle_exit_seconds
            deadline = (
                time.monotonic() + idle
                if idle is not None and self.settings.end_of_chain == 'exit'
                else None
            )
            while (claim := await self._claim()) is None:
                if deadline is not None and time.monotonic() >= deadline:
                    LOGGER.info('No chain in %d s: going offline', idle)
                    self.idle_expired = True
                    await self.api.finish(self.runner_id, self.runner_token)
                    return
            self.claimed = True
            self.proxy_env = self.egress_proxy(claim)
            await self.label_pod(claim)
            layout = task.Layout(WORK / str(claim['chain_id']))
            try:
                layout.make()
                await self.run_chain(claim, layout)
            finally:
                await self.end_chain(layout.root)
            await self.api.finish(self.runner_id, self.runner_token)
        finally:
            heartbeat.cancel()

    async def fresh_pod(self) -> bool:
        """Whether the pod has no egress labels of an earlier chain.

        A runner container that crashed restarts in the same pod, and
        the labels of its old chain stay on the pod. A new chain must
        not get that access, so the runner claims nothing: in a
        Deployment it deletes the pod, and the ReplicaSet starts a
        clean one.

        Raises:
            SystemExit: The labels cannot be read (fail closed).

        """
        labels = await kube.own_pod_labels()
        if labels is None:
            raise SystemExit('Cannot read the egress labels of the pod')
        held = sorted(k for k in labels if k.startswith(egress.LABEL_PREFIX))
        if not held:
            return True
        LOGGER.error(
            'The pod has egress labels of an earlier chain: %s',
            ', '.join(held),
        )
        if self.settings.end_of_chain == 'delete_pod':
            await kube.delete_own_pod()
        return False

    async def label_pod(self, claim: Body) -> None:
        """Label the pod with the egress destinations of the chain
        before any task starts (PRD 5.7). A child claim has the same
        list. When the label fails, the pod has less access."""
        if not self.settings.egress_enforced:
            return
        self.egress = typing.cast('list[Body]', api.items(claim, 'egress'))
        if self.egress and not await kube.label_own_pod(
            egress.labels(self.egress)
        ):
            LOGGER.error('The pod has no egress labels')

    def egress_proxy(self, claim: Body) -> dict[str, str]:
        """The proxy environment, with the proxy token of the claim and
        the CIDRs of its egress in ``NO_PROXY``. :meth:`_start` gives the
        token to the redactor."""
        if not self.settings.egress_proxy_url:
            return {}
        token = str(claim.get('proxy_token') or '')
        return outbound.proxy_env(
            outbound.proxy_url(self.settings.egress_proxy_url, token),
            self.settings.api_url,
            self.settings.mcp_url,
            egress=typing.cast('list[Body]', api.items(claim, 'egress')),
        )

    def remove_old_workspaces(self) -> None:
        """Remove the workspace and the published plugins of a chain
        that a crash left behind."""
        for path in WORK.iterdir():
            try:
                uuid.UUID(path.name)
            except ValueError:
                continue
            LOGGER.warning('Removing the old workspace %s', path)
            with privilege.effective(privilege.AGENT):
                shutil.rmtree(path, ignore_errors=True)
        with privilege.effective():
            for path in task.PUBLISHED_PLUGINS.iterdir():
                shutil.rmtree(path, ignore_errors=True)
        _clear_tmp()

    async def end_chain(self, workspace: pathlib.Path) -> None:
        """Kill every ``agent`` process in both containers, then remove
        the workspace as ``agent`` and its published plugins as root."""
        privilege.kill_agent()
        try:
            await ipc.call({'op': 'end_chain'})
        except OSError as err:
            # The executor is gone, and its children with it.
            LOGGER.warning('end_chain failed: %s', err)
        with privilege.effective(privilege.AGENT):
            shutil.rmtree(workspace, ignore_errors=True)
        _clear_tmp()
        with privilege.effective():
            shutil.rmtree(
                task.PUBLISHED_PLUGINS / workspace.name, ignore_errors=True
            )
        if workspace.exists():
            LOGGER.error('Could not remove %s', workspace)

    @property
    def claim_pod(self) -> str | None:
        """The pod uid for a claim, only with the egress proxy: without
        it, the claim gets no proxy token, so it cannot fail on its
        size."""
        return (
            self.settings.pod_uid if self.settings.egress_proxy_url else None
        )

    async def _claim(self) -> Body | None:
        """Claim a chain; ``None`` when no chain waits.

        A server or network error keeps the registration: log, pause,
        and return ``None``. Other refusals (an invalid runner
        credential) end the cycle, so the runner registers again.
        """
        try:
            return await self.api.claim(
                self.runner_id, self.runner_token, CLAIM_WAIT, self.claim_pod
            )
        except (api.Refused, httpx.HTTPError) as err:
            if (
                isinstance(err, api.Refused)
                and err.status < http.HTTPStatus.INTERNAL_SERVER_ERROR
            ):
                raise
            LOGGER.warning('Claim failed: %s', err)
        await asyncio.sleep(RETRY_SECONDS)
        return None

    def _write_credential(self, name: str, value: str) -> None:
        old = os.umask(0o077)
        try:
            (self.credentials / name).write_text(value)
        finally:
            os.umask(old)

    async def heartbeat(self, lease_seconds: int) -> None:
        """Renew the lease. Fence before it expires (plan section 4.3).

        The margin is a third of the lease. The time to stop is one
        ``SIGKILL``. Only a cancel at the end of the chain stops the
        heartbeat; if it stops for any other reason, the runner fences.
        """
        try:
            await self._renew(lease_seconds)
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001 - nothing renews the lease
            _fence(f'the heartbeat stopped: {type(err).__name__}')
        _fence('the heartbeat stopped')

    async def _renew(self, lease_seconds: int) -> None:
        margin = lease_seconds / 3
        expires = time.monotonic() + lease_seconds
        while True:
            deadline = expires - margin
            await asyncio.sleep(
                max(0.0, min(lease_seconds / 5, deadline - time.monotonic()))
            )
            sent = time.monotonic()
            try:
                async with asyncio.timeout(max(0.1, deadline - sent)):
                    renewed = await self.api.heartbeat(
                        self.runner_id, self.runner_token, self.open_tasks()
                    )
                expires = sent + lease_seconds
                self.renew_api_tokens(renewed)
            except api.Refused as err:
                if err.status == http.HTTPStatus.UNAUTHORIZED:
                    _fence(f'imbi-api does not know the runner: {err.code}')
                LOGGER.warning('Heartbeat refused: %s', err)
            except Exception as err:  # noqa: BLE001 - a failed renewal
                # Only the type: a message can hold a response body.
                LOGGER.warning('Heartbeat failed: %s', type(err).__name__)
            if time.monotonic() >= expires - margin:
                _fence('the lease was not renewed')

    def open_tasks(self) -> list[str]:
        """The short ids of the task runs that have not ended."""
        return [
            short_id for short_id, run in self.runs.items() if not run.done()
        ]

    def renew_api_tokens(self, renewed: dict[str, str]) -> None:
        """Swap in the new agent API tokens (memory only)."""
        for task_run in self.task_runs:
            token = renewed.get(task_run.api.short_id)
            if token:
                self.redactor.add(token)
                task_run.api_token = token

    async def run_chain(self, claim: Body, layout: task.Layout) -> None:
        """Run the root task, then wait for every child task that it
        started (plan section 4.2)."""
        self.layout = layout
        await self._start(claim, build=True)
        while pending := [run for run in self.runs.values() if not run.done()]:
            await asyncio.gather(*pending)

    def _start(self, claim: Body, *, build: bool) -> asyncio.Task[Body]:
        assert self.layout is not None  # noqa: S101 - set by run_chain
        self.redactor.add(
            str(claim['agent_token']),
            str(claim.get('api_token') or ''),
            str(claim.get('proxy_token') or ''),
        )
        kind = swarm.SwarmRun if swarm.is_swarm(claim) else task.TaskRun
        task_run = kind(
            self.api,
            claim,
            self.layout,
            self.redactor,
            instance=self.settings.instance,
            transcripts=self.credentials / 'transcripts',
            model=self.settings.model,
            build=build,
            children=self.run_child,
            mcp_url=self.settings.mcp_url,
            egress=self.egress,
            proxy_env=self.proxy_env,
        )
        self.task_runs.append(task_run)
        run = asyncio.create_task(task_run.run())
        self.runs[str(claim['task']['short_id'])] = run
        return run

    async def run_child(self, short_id: str) -> Body:
        """Claim child tasks of the chain until ``short_id`` runs, then
        wait for it (H2: a second SDK instance with the child agent's
        identity, in the same workspace).

        Two parents can make children at once, so a claim can return
        the child of the other parent; it starts too, and is in
        :attr:`runs` before the lock is released. The wait is shielded:
        a cancel of the parent does not cancel the child.
        """
        async with self.claiming:
            while short_id not in self.runs:
                claim = await self.api.chain_claim(
                    self.runner_id, self.runner_token, self.claim_pod
                )
                if claim is None:
                    return {'short_id': short_id, 'status': 'not_claimed'}
                self._start(claim, build=False)
        return await asyncio.shield(self.runs[short_id])


def main() -> None:
    """Start as uid 0, read the root-only secrets, drop, and serve."""
    settings = Settings.from_environment()
    pool_credential = (
        privilege.read_root_file(f'{POOL_CREDENTIAL}/client_id'),
        privilege.read_root_file(f'{POOL_CREDENTIAL}/client_secret'),
    )
    credentials = privilege.make_private_dir(CREDENTIALS, privilege.RUNNER)
    # An emptyDir is mode 0777: agent could rename a published plugin.
    task.PUBLISHED_PLUGINS.chmod(0o755)
    # The sticky bit: a user cannot remove or rename the files of another.
    task.SHARED_TMP.chmod(0o1777)
    privilege.drop(privilege.RUNNER)
    # Read from the runner's own environment, which the CLI inherits.
    os.environ['CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK'] = '1'
    runner = Runner(settings, pool_credential, credentials)

    async def stop() -> None:
        try:
            async with asyncio.timeout(SHUTDOWN_SECONDS):
                await runner.shutdown()
        except TimeoutError:
            _fence('the shutdown did not end in time')
        os._exit(0)

    async def run() -> None:
        loop = asyncio.get_running_loop()
        stopping: list[asyncio.Task[None]] = []

        def on_signal() -> None:
            if not stopping:
                stopping.append(loop.create_task(stop()))

        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, on_signal)
        try:
            await runner.serve()
        except asyncio.CancelledError:
            # The shutdown cancels the task runs; it exits the process.
            if not stopping:
                raise
            await stopping[0]

    asyncio.run(run())
