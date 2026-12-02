"""The workspace archive of a failed project run (ADR 0029).

A project run that fails in an action can keep its working directory
as a gzip tar archive. A resume extracts it into a new working
directory. The archive holds regular files and directories only: the
engine makes the ``workflow`` link again, and an archive with a link,
a device file, or a path out of the directory is refused.
"""

import pathlib
import tarfile

#: Change this when the layout of the archive or the meaning of
#: ``models.ResumePoint`` changes: a resume refuses an archive of
#: another format.
FORMAT = 1
#: The largest archive (compressed). imbi-api has the same limit.
MAX_ARCHIVE_BYTES = 100 * 1024 * 1024
#: The largest total size of the files in an archive.
MAX_EXTRACTED_BYTES = 2 * 1024 * 1024 * 1024
MAX_MEMBERS = 200_000
#: The engine makes this link in each working directory.
_WORKFLOW = 'workflow'


class UnsafeArchiveError(ValueError):
    """The archive has a member that a resume does not extract, or it is
    too large."""


def _regular(member: tarfile.TarInfo) -> tarfile.TarInfo:
    if not (member.isfile() or member.isdir()):
        raise UnsafeArchiveError(
            f'{member.name}: not a regular file or a directory'
        )
    return member


def create(directory: pathlib.Path, archive: pathlib.Path) -> None:
    """Write ``directory``, without the ``workflow`` link, to ``archive``.

    Raises:
        UnsafeArchiveError: The directory has a link or a special file
            (a resume could not extract it), or the archive is too large.
            ``archive`` is then removed.

    """
    try:
        with tarfile.open(archive, 'w:gz') as tar:
            for child in sorted(directory.iterdir()):
                if child.name != _WORKFLOW:
                    tar.add(child, child.name, filter=_regular)
        if archive.stat().st_size > MAX_ARCHIVE_BYTES:
            raise UnsafeArchiveError(  # noqa: TRY301 - removed below
                f'The archive is more than {MAX_ARCHIVE_BYTES} bytes'
            )
    except BaseException:
        archive.unlink(missing_ok=True)
        raise


def extract(archive: pathlib.Path, directory: pathlib.Path) -> None:
    """Extract ``archive`` into ``directory``.

    Raises:
        UnsafeArchiveError: The archive is too large, has too many
            members or a member that is not a regular file or a
            directory, or has a path out of ``directory`` or at
            ``workflow``.

    """
    if archive.stat().st_size > MAX_ARCHIVE_BYTES:
        raise UnsafeArchiveError(
            f'The archive is more than {MAX_ARCHIVE_BYTES} bytes'
        )
    with tarfile.open(archive, 'r:gz') as tar:
        members: list[tarfile.TarInfo] = []
        total = 0
        for member in tar:
            _regular(member)
            path = pathlib.PurePosixPath(member.name)
            if (
                path.is_absolute()
                or '..' in path.parts
                or path.parts[:1] == (_WORKFLOW,)
            ):
                raise UnsafeArchiveError(f'{member.name}: a refused path')
            total += member.size
            members.append(member)
            if total > MAX_EXTRACTED_BYTES or len(members) > MAX_MEMBERS:
                raise UnsafeArchiveError('The archive is too large')
        try:
            # The data filter refuses absolute paths and paths out of
            # the directory, and removes set-id and executable-by-others
            # mode bits.
            tar.extractall(directory, members=members, filter='data')
        except tarfile.FilterError as error:
            raise UnsafeArchiveError(str(error)) from error
