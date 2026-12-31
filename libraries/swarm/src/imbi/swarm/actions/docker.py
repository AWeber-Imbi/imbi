# Moved from imbi-automations (ADR 0029): not yet clean under the
# repository lint rules.
# ruff: noqa: ASYNC109
"""Docker operations for workflow execution.

The swarm runner has no Docker daemon. ``extract`` uses ``crane``, which
reads the image from the registry with no daemon: ``crane export``
writes the flattened file system of the image as a tar archive, and the
action copies the source path out of it. ``build``, ``pull``, and
``push`` fail with a clear message (ADR 0029).
"""

import asyncio
import pathlib
import shutil
import tarfile
import tempfile

import pydantic

from imbi.swarm import mixins, models, prompts, utils


def _member_filter(
    member: tarfile.TarInfo, path: str
) -> tarfile.TarInfo | None:
    """Apply the ``data`` filter, and skip a member that it refuses.

    An image is not trusted: the filter refuses absolute paths, paths
    out of the destination, and device files.
    """
    try:
        return tarfile.data_filter(member, path)
    except tarfile.FilterError:
        return None


def _extract(
    archive: pathlib.Path,
    source: str,
    scratch: pathlib.Path,
    destination: pathlib.Path,
) -> None:
    """Copy ``source`` (a file or a directory) out of an image archive.

    As ``docker cp``: ``destination`` becomes the copy of ``source``.

    Raises:
        RuntimeError: If the image has no ``source`` path

    """
    name = source.strip('/')
    root = scratch / 'root'
    with tarfile.open(archive) as tar:
        members = [
            member
            for member in tar.getmembers()
            if not name
            or member.name.strip('/') == name
            or member.name.strip('/').startswith(f'{name}/')
        ]
        if not members:
            raise RuntimeError(f'{source} is not in the image')
        tar.extractall(root, members=members, filter=_member_filter)  # noqa: S202
    extracted = root / name
    if not extracted.exists():
        raise RuntimeError(f'{source} is not safe to extract from the image')
    if extracted.is_dir():
        shutil.copytree(extracted, destination, dirs_exist_ok=True)
    else:
        shutil.copy2(extracted, destination)


class DockerActions(mixins.WorkflowLoggerMixin):
    """Executes the docker ``extract`` command with ``crane``."""

    def __init__(
        self,
        configuration: models.Configuration,
        context: models.WorkflowContext,
        verbose: bool,
    ) -> None:
        super().__init__(verbose)
        self._set_workflow_logger(context.workflow)
        self.configuration = configuration
        self.context = context

    async def execute(self, action: models.WorkflowDockerAction) -> None:
        """Execute a docker action based on the command type.

        Args:
            context: Workflow context
            action: Docker action containing the command and parameters

        Raises:
            RuntimeError: If docker operation fails
            ValueError: If required parameters are missing or invalid

        """
        if action.command != models.WorkflowDockerActionCommand.extract:
            raise RuntimeError(
                f'docker {action.command} is not available: the swarm '
                'runner has no Docker daemon. Only docker extract is '
                'available.'
            )
        await self._execute_extract(action)

    async def _execute_extract(
        self, action: models.WorkflowDockerAction
    ) -> None:
        """Execute docker extract command to copy files from container."""
        image = (
            prompts.render(self.context, template=str(action.image))
            if prompts.has_template_syntax(action.image)
            else action.image
        )
        # A colon before the last slash is a registry port, not a tag.
        if ':' not in image.rsplit('/', 1)[-1] and '@' not in image:
            image = f'{image}:{action.tag}'

        # Build destination path using resolve_path for proper scheme handling
        # Convert file:// scheme to extracted:// for docker extract actions
        dest_url = action.destination
        if str(dest_url).startswith('file:///'):
            dest_url = pydantic.AnyUrl(
                str(dest_url).replace('file:///', 'extracted:///', 1)
            )
        dest_path = utils.resolve_path(
            self.context, dest_url, default_scheme='extracted'
        )
        self.logger.info(
            '%s [%s/%s] %s extracting %s from container %s to %s',
            self.context.imbi_project.slug,
            self.context.current_action_index,
            self.context.total_actions,
            action.name,
            action.source,
            image,
            dest_path,
        )
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as scratch:
            archive = pathlib.Path(scratch) / 'image.tar'
            await self._run_docker_command(
                ['crane', 'export', image, str(archive)], action.timeout
            )
            await asyncio.to_thread(
                _extract,
                archive,
                str(action.source),
                pathlib.Path(scratch),
                dest_path,
            )
        self.logger.info(
            '%s [%s/%s] %s extracted %s to %s',
            self.context.imbi_project.slug,
            self.context.current_action_index,
            self.context.total_actions,
            action.name,
            action.source,
            dest_path,
        )

    async def _run_docker_command(
        self, command: list[str], timeout: str = '1h'
    ) -> tuple[int, str, str]:
        """Run a command; raise RuntimeError when it fails or times out."""
        try:
            returncode, stdout, stderr = await utils.run_command(
                command, timeout_seconds=utils.parse_timeout(timeout)
            )
        except FileNotFoundError as exc:
            raise RuntimeError(
                f'{command[0]} not found - is it installed and in PATH?'
            ) from exc
        if returncode != 0:
            raise RuntimeError(
                f'{command[0]} failed (exit code {returncode}): '
                f'{stderr or stdout}'
            )
        return returncode, stdout, stderr
