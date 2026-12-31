"""The workspace archive of a failed project run (ADR 0029).

A project run that fails in an action can keep its working directory
as a gzip tar archive. A resume extracts it into a new working
directory, with the ``data`` filter of :mod:`tarfile`: it refuses a
link that points out of the directory, a path out of the directory, and
a device file. The engine makes the ``workflow`` link again.

The template variables of the failed run go in the archive, at
``.imbi-swarm/variables.json``, and not in the manifest: they can hold
sensitive data, and imbi-api returns the manifest.
"""

import io
import itertools
import json
import os
import pathlib
import posixpath
import shutil
import tarfile
import typing

#: Change this when the layout of the archive or the meaning of
#: ``models.ResumePoint`` changes: a resume refuses an archive of
#: another format.
FORMAT = 2
#: The largest archive (compressed). imbi-api has the same limit.
if typing.TYPE_CHECKING:
    import collections.abc

MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
#: The largest total size of the files in an archive.
MAX_EXTRACTED_BYTES = 2 * 1024 * 1024 * 1024
MAX_MEMBERS = 200_000
#: The engine makes this link in each working directory.
_WORKFLOW = 'workflow'
#: During an extract, ``workflow`` points here, out of the directory, so
#: a path through ``workflow`` resolves out of the directory.
_SENTINEL = '/nonexistent-imbi-swarm-workflow'
#: The engine state in the archive: a directory with ``variables.json``.
_STATE = '.imbi-swarm'
_VARIABLES = 'variables.json'


class UnsafeArchiveError(ValueError):
    """The archive has a member that a resume does not extract, or it is
    too large."""


class _Capped(io.FileIO):
    """A file that refuses a write past :data:`MAX_ARCHIVE_BYTES`, so a
    large workspace stops at the limit, not after it is compressed."""

    size = 0

    def write(self, data: collections.abc.Buffer) -> int:
        self.size += memoryview(data).nbytes
        if self.size > MAX_ARCHIVE_BYTES:
            raise UnsafeArchiveError(
                f'The archive is more than {MAX_ARCHIVE_BYTES} bytes'
            )
        return super().write(data)


def create(directory: pathlib.Path, archive: pathlib.Path) -> None:
    """Write ``directory``, without the ``workflow`` link, to ``archive``.

    Raises:
        UnsafeArchiveError: The archive is too large, it has more
            members or file bytes than :func:`extract` accepts, or it has
            a link or a special file that :func:`extract` refuses.
            ``archive`` is then removed.

    """
    count = total = 0

    def limit(member: tarfile.TarInfo) -> tarfile.TarInfo:
        nonlocal count, total
        count += 1
        total += member.size
        if total > MAX_EXTRACTED_BYTES or count > MAX_MEMBERS:
            raise UnsafeArchiveError('The archive is too large')
        if member.issym() and posixpath.isabs(member.linkname):
            raise UnsafeArchiveError(
                f'{member.name}: a link to {member.linkname}'
            )
        # The data filter of extract refuses a device or a FIFO.
        if not (
            member.isreg()
            or member.isdir()
            or member.issym()
            or member.islnk()
        ):
            raise UnsafeArchiveError(f'{member.name}: a special file')
        if member.issym() or member.islnk():
            _check_link(member)
        if member.issym() and _collapses(member.linkname):
            raise UnsafeArchiveError(
                f'{member.name}: a link to {member.linkname}'
            )
        return member

    try:
        # A resume cannot extract an archive with such a link, so do not
        # keep one.
        _check_tree(directory)
        with (
            _Capped(archive, 'wb') as capped,
            tarfile.open(fileobj=capped, mode='w:gz') as tar,
        ):
            for child in sorted(directory.iterdir()):
                if child.name != _WORKFLOW:
                    tar.add(child, child.name, filter=limit)
    except BaseException:
        archive.unlink(missing_ok=True)
        raise


def _collapses(linkname: str) -> bool:
    """Return True when the ``data`` filter changes what ``linkname``
    resolves to.

    The ``data`` filter of :func:`extract` normalizes a link target, so
    ``alias/../note`` becomes ``note``. When ``alias`` is a link, the
    target is then another file. A leading ``..`` stays. The filter also
    removes a trailing ``/`` or ``/.``, so ``note/`` (which does not
    resolve to a file) becomes ``note`` (which does).

    """
    if linkname.endswith(('/', '/.')):
        return True
    parts = [p for p in linkname.split('/') if p not in ('', '.')]
    return '..' in itertools.dropwhile(lambda p: p == '..', parts)


def _check_link(member: tarfile.TarInfo) -> None:
    """Refuse a link that points into ``workflow`` or out of the directory.

    The ``data`` filter cannot see this: the engine makes the
    ``workflow`` link after the extract, and that link points out of
    the working directory. A write through such a link then escapes.

    """
    if member.issym():
        target = posixpath.join(
            posixpath.dirname(member.name), member.linkname
        )
    else:
        target = member.linkname
    target = posixpath.normpath(target)
    if (
        target.split('/', 1)[0] == _WORKFLOW
        or target == '..'
        or target.startswith('../')
    ):
        raise UnsafeArchiveError(f'{member.name}: a link to {member.linkname}')


def _check_tree(directory: pathlib.Path) -> None:
    """Refuse a link in ``directory`` that resolves into ``workflow`` or
    out of ``directory``.

    The lexical check of each member cannot see a chain of links (``d``
    to ``.``, then ``e`` to ``d/workflow``), so this check uses the
    real paths after the extract.

    """
    root = directory.resolve()
    workflow = root / _WORKFLOW
    for parent, dirnames, filenames in os.walk(root, followlinks=False):
        for name in dirnames + filenames:
            path = pathlib.Path(parent, name)
            if path == workflow or not path.is_symlink():
                continue
            target = pathlib.Path(os.path.realpath(path))
            if not target.is_relative_to(root) or target.is_relative_to(
                workflow
            ):
                raise UnsafeArchiveError(
                    f'{path.relative_to(root)}: a link to {path.readlink()}'
                )


def _remove(path: pathlib.Path) -> None:
    """Remove ``path``. A link is not followed."""
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def write_variables(
    directory: pathlib.Path, variables: dict[str, typing.Any]
) -> None:
    """Write ``variables`` to ``directory``, for :func:`create`."""
    state = directory / _STATE
    # An action can leave a link at this path: do not write through it.
    _remove(state)
    state.mkdir()
    (state / _VARIABLES).write_text(json.dumps(variables, default=str))


def read_variables(directory: pathlib.Path) -> dict[str, typing.Any]:
    """Return the variables in ``directory`` after :func:`extract`, and
    remove them from it."""
    state = directory / _STATE
    path = state / _VARIABLES
    try:
        if state.is_symlink() or path.is_symlink() or not path.is_file():
            return {}
        found = json.loads(path.read_text())
    finally:
        _remove(state)
    return found if isinstance(found, dict) else {}


def _clear(directory: pathlib.Path) -> None:
    """Remove the contents of ``directory``. A link is not followed."""
    for child in directory.iterdir():
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()


def extract(archive: pathlib.Path, directory: pathlib.Path) -> None:
    """Extract ``archive`` into ``directory``.

    Raises:
        UnsafeArchiveError: The archive is too large or has too many
            members, has a member at ``workflow`` or a link into
            ``workflow`` or out of ``directory``, or the ``data`` filter
            refuses a member (a link or a path out of ``directory``, or
            a device file). ``directory`` is then empty.

    """
    if archive.stat().st_size > MAX_ARCHIVE_BYTES:
        raise UnsafeArchiveError(
            f'The archive is more than {MAX_ARCHIVE_BYTES} bytes'
        )
    with tarfile.open(archive, 'r:gz') as tar:
        members: list[tarfile.TarInfo] = []
        total = 0
        for member in tar:
            # The data filter removes a leading slash, so "/workflow"
            # extracts at "workflow".
            name = posixpath.normpath(member.name.lstrip('/'))
            if name.split('/', 1)[0] == _WORKFLOW:
                raise UnsafeArchiveError(f'{member.name}: a reserved path')
            if member.issym() or member.islnk():
                _check_link(member)
            total += member.size
            members.append(member)
            if total > MAX_EXTRACTED_BYTES or len(members) > MAX_MEMBERS:
                raise UnsafeArchiveError('The archive is too large')
        sentinel = directory / _WORKFLOW
        sentinel.symlink_to(_SENTINEL)
        try:
            try:
                tar.extractall(directory, members=members, filter='data')
            except tarfile.FilterError as error:
                raise UnsafeArchiveError(str(error)) from error
            _check_tree(directory)
        except BaseException:
            _clear(directory)
            raise
        # The engine makes the real link.
        sentinel.unlink()
