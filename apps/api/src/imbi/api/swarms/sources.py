"""Swarm sources: git repositories that hold swarm directories (ADR
0029, Sources).

A sync resolves the ref of a source to a commit, lists the tree at that
commit, and reads each ``<path>/<dir>/workflow.toml``. Each directory
that validates is a swarm: the slug is the directory name in lower
case, with ``_`` changed to ``-`` (the CLI rule). A new git tree SHA of
the directory makes a new draft version, which a person activates after
a review of :func:`diff`. The other files of a sourced version stay in
git.

A commit that the last good sync read, and a directory whose tree did
not change, are not read again, unless the allowed marketplaces changed
since that sync: then each directory is read again. Activation
validates again with the current configuration.

The reads use the repository readers of the plugin marketplaces
(:mod:`imbi.api.harness.marketplaces`): each GitHub integration of the
organization, then a credential-free reader of a public repository.
"""

import asyncio
import collections
import difflib
import io
import json
import logging
import posixpath
import tomllib
import typing
from collections import abc

import orjson
import pydantic

from imbi.api import harness
from imbi.api.harness import marketplaces, platform
from imbi.api.swarms import store as swarm_store
from imbi.api.swarms import validation
from imbi.common import graph
from imbi.common.plugins import base
from imbi.swarm.models import workflow

LOGGER = logging.getLogger(__name__)

Row = swarm_store.Row

WORKFLOW_FILE = 'workflow.toml'
#: The name of the definition file before ``workflow.toml``.
OLD_FILE = 'config.toml'
#: The git mode of a symbolic link.
SYMLINK_MODE = '120000'
#: The repository reads that run at one time.
_CONCURRENCY = 8
#: The most bytes of ``workflow.toml`` files that one sync reads.
READ_BUDGET = 64 * 1024 * 1024

SyncError = marketplaces.SyncError


class SourceDirectory(pydantic.BaseModel):
    """One swarm directory that a sync found."""

    path: str
    slug: str
    tree_sha: str
    #: Why the directory is not a valid swarm: ``<file>: <field>: <msg>``.
    errors: list[str] = []
    #: ``new`` (a new draft), ``unchanged``, or ``slug_in_use``. ``None``:
    #: not saved, because of ``errors`` or because it was a test.
    result: typing.Literal['new', 'unchanged', 'slug_in_use'] | None = None
    #: The newest version of the swarm after the sync.
    version: int | None = None

    def unchanged(self) -> SourceDirectory:
        """This directory, found again with the same tree."""
        return self.model_copy(
            update={
                'result': 'unchanged' if self.result == 'new' else self.result
            }
        )


class Snapshot(typing.NamedTuple):
    sha: str
    directories: list[SourceDirectory]
    #: The definition and the size of each directory to save, by path.
    definitions: dict[str, tuple[Row, int]]


class Context(typing.NamedTuple):
    """What a read needs from the organization, looked up once."""

    readers: marketplaces.Readers
    allowed_marketplaces: list[str]


async def context(
    db: graph.Graph,
    runners: harness.HarnessStore,
    org_slug: str,
    organization_id: str,
) -> Context:
    readers = await marketplaces.organization_readers(db, org_slug)
    return Context(
        readers, await allowed_marketplaces(runners, organization_id)
    )


async def allowed_marketplaces(
    runners: harness.HarnessStore, organization_id: str
) -> list[str]:
    """The marketplaces that a definition of the organization can use,
    sorted."""
    _, config = await platform.load(runners, organization_id)
    return sorted(config.allowed_marketplaces)


async def _gather[T](reads: abc.Iterable[abc.Awaitable[T]]) -> list[T]:
    """Await ``reads``, at most :data:`_CONCURRENCY` at one time, and
    return their results in order. When one read fails, cancel and
    await the others before the error goes up."""
    limit = asyncio.Semaphore(_CONCURRENCY)
    pending = list(reads)

    async def one(read: abc.Awaitable[T]) -> T:
        async with limit:
            return await read

    tasks = [asyncio.ensure_future(one(read)) for read in pending]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for read in pending:
            if asyncio.iscoroutine(read):
                read.close()  # A read that did not start: no warning.
        raise


async def _tree(
    readers: marketplaces.Readers, url: str, sha: str
) -> list[base.TreeEntry]:
    """List the tree of a commit, or of a tree (paths relative to it)."""

    async def read(
        handler: base.RepositoryReader,
        ctx: base.PluginContext,
        credentials: dict[str, str],
    ) -> list[base.TreeEntry]:
        return await handler.list_tree(ctx, credentials, sha)

    return await marketplaces.read_repository(
        readers, url, read, f'tree {sha} not found'
    )


def _has_nul(value: object) -> bool:
    """Whether a key or a value of a parsed definition has a NUL.

    An explicit stack, because tomllib accepts nesting deeper than
    the recursion limit permits.
    """
    pending: list[object] = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            if '\x00' in item:
                return True
        elif isinstance(item, dict):
            for k, v in typing.cast('dict[str, object]', item).items():
                pending.extend((k, v))
        elif isinstance(item, list):
            pending.extend(typing.cast('list[object]', item))
    return False


def _parse(
    data: bytes, allowed_marketplaces: list[str], files: abc.Collection[str]
) -> Row | list[str]:
    """Return the validated definition, or the errors. ``files`` are the
    paths of the other files, relative to the directory."""
    try:
        definition = tomllib.loads(data.decode())
    except UnicodeDecodeError:
        return [f'{WORKFLOW_FILE}: the file is not UTF-8 text']
    except tomllib.TOMLDecodeError as error:
        return [f'{WORKFLOW_FILE}: {error}']
    # PostgreSQL JSONB cannot hold NUL.
    if _has_nul(definition):
        return [f'{WORKFLOW_FILE}: a key or a value has a NUL character']
    try:
        return validation.validate(definition, allowed_marketplaces, files)
    except validation.InvalidDefinition as error:
        return [f'{WORKFLOW_FILE}: {message}' for message in error.errors]


def _children(
    entries: list[base.TreeEntry], root: str
) -> dict[str, list[base.TreeEntry]]:
    """The blobs under each child directory of ``root``, by its path."""
    prefix = f'{root}/' if root else ''
    found: dict[str, list[base.TreeEntry]] = {}
    for entry in entries:
        if entry.type != 'blob' or not entry.path.startswith(prefix):
            continue
        child, slash, _ = entry.path[len(prefix) :].partition('/')
        if slash:
            found.setdefault(prefix + child, []).append(entry)
    return found


_RENAME = f'{OLD_FILE}: rename it to {WORKFLOW_FILE}'


def _legacy_only(found: SourceDirectory) -> bool:
    """Whether a directory has a ``config.toml`` and no ``workflow.toml``."""
    return _RENAME in found.errors


def _check(
    found: SourceDirectory, files: list[base.TreeEntry]
) -> SourceDirectory:
    """Add the errors that need no file read: the slug, the symbolic
    links, and the sizes."""
    if not validation.check_slug(found.slug):
        found.errors.append(
            f'{found.path}: the directory name does not make a valid '
            'slug (letters, digits, - and _)'
        )
    # The tree SHA of a directory does not change when the target of a
    # link changes, so a sync would not see that change.
    found.errors.extend(
        f'{e.path}: the file is a symbolic link'
        for e in files
        if e.mode == SYMLINK_MODE
    )
    found.errors.extend(
        f'{e.path}: the file is larger than 1 MiB'
        for e in files
        if (e.size or 0) > validation.MAX_FILE_BYTES
    )
    return found


type _Pending = list[tuple[SourceDirectory, str, list[base.TreeEntry]]]


async def _definitions(
    ctx: Context, url: str, sha: str, pending: _Pending
) -> dict[str, tuple[Row, int]]:
    """Read and validate the ``workflow.toml`` of each pending
    directory: return the definition and the size of each that is
    valid, by path, and add the errors to the others.

    Raises:
        SyncError: A file cannot be read, the tree gives no size for a
            file, or the files are larger than :data:`READ_BUDGET` in
            total.

    """
    # The size limits need the size of each file: do not count an
    # unknown size as zero.
    for _, _, files in pending:
        for e in files:
            if type(e.size) is not int:
                raise SyncError(
                    f'{e.path}: the git tree gives no size for the file '
                    f'at {sha[:7]}'
                )
    total = sum(
        typing.cast('int', e.size)
        for _, path, files in pending
        for e in files
        if e.path == path
    )
    if total > READ_BUDGET:
        raise SyncError(
            f'the {WORKFLOW_FILE} files to read are larger than '
            f'{READ_BUDGET // 1024 // 1024} MiB in total; split the '
            'source into sources with smaller paths'
        )
    read_file = marketplaces.bytes_reader(ctx.readers, url, sha)
    blobs = await _gather(read_file(p) for _, p, _ in pending)
    definitions: dict[str, tuple[Row, int]] = {}
    for (found, definition_path, files), data in zip(
        pending, blobs, strict=True
    ):
        if data is None:
            # The tree lists the file: keep the last good sync and retry.
            raise SyncError(f'{definition_path} cannot be read at {sha[:7]}')
        parsed = _parse(
            data,
            ctx.allowed_marketplaces,
            {
                e.path[len(found.path) + 1 :]
                for e in files
                if e.path != definition_path
            },
        )
        if isinstance(parsed, list):
            found.errors.extend(parsed)
            continue
        # The size that Version.size measures for an editable version.
        size = len(orjson.dumps(parsed)) + sum(
            e.size or 0 for e in files if e.path != definition_path
        )
        if size > validation.MAX_VERSION_BYTES:
            found.errors.append(
                f'{found.path}: the version is larger than 10 MiB'
            )
        if not found.errors:
            definitions[found.path] = (parsed, size)
    return definitions


async def read(
    ctx: Context,
    url: str,
    ref: str | None,
    path: str,
    head_sha: str | None = None,
    known: abc.Sequence[SourceDirectory] = (),
) -> Snapshot:
    """Read and validate each swarm directory of a repository: each
    child directory of ``path`` with a ``workflow.toml``, or with only
    a ``config.toml`` (reported as an error).

    ``head_sha`` and ``known`` are the result of the last good sync:
    at the same commit nothing is read again, and a directory with the
    same tree keeps its result. A directory whose slug another swarm
    used is read again, because that swarm can be gone, and so is a
    directory whose slug another directory starts or stops using.

    Raises:
        SyncError: The repository, the ref, or ``path`` cannot be read.

    """
    readers = ctx.readers
    sha = await marketplaces.resolve_ref(
        readers, url, ref, f'ref {ref or "(default branch)"} not found'
    )
    retry = {d.path for d in known if d.result == 'slug_in_use'}
    if sha == head_sha and not retry:
        return Snapshot(sha, [d.unchanged() for d in known], {})
    entries = await _tree(readers, url, sha)
    trees = {e.path: e.sha for e in entries if e.type == 'tree'}
    root = path.strip('/')
    if root and root not in trees:
        raise SyncError(f'{root} is not a directory at {sha[:7]}')
    before = {d.path: d for d in known}
    children = sorted(_children(entries, root).items())
    # The slug of each directory with a workflow.toml: a directory with
    # only a config.toml cannot be saved, so it takes no slug.
    slugs = collections.Counter(
        validation.slug(posixpath.basename(dir_path))
        for dir_path, files in children
        if f'{dir_path}/{WORKFLOW_FILE}' in {e.path for e in files}
    )
    known_slugs = collections.Counter(
        d.slug for d in known if not _legacy_only(d)
    )
    directories: list[SourceDirectory] = []
    pending: _Pending = []
    for dir_path, files in children:
        names = {e.path[len(dir_path) + 1 :] for e in files}
        old = before.get(dir_path)
        if (
            old
            and old.tree_sha == trees[dir_path]
            and dir_path not in retry
            and slugs[old.slug] == known_slugs[old.slug]
        ):
            directories.append(old.unchanged())
            continue
        found = SourceDirectory(
            path=dir_path,
            slug=validation.slug(posixpath.basename(dir_path)),
            tree_sha=trees[dir_path],
        )
        if WORKFLOW_FILE not in names:
            if OLD_FILE in names:
                found.errors.append(_RENAME)
                directories.append(found)
            continue
        directories.append(_check(found, files))
        # A directory with an error here cannot be saved: do not read it.
        if not found.errors:
            pending.append((found, f'{dir_path}/{WORKFLOW_FILE}', files))
    definitions = await _definitions(ctx, url, sha, pending)
    # Two directories with one slug would save as one swarm: save neither.
    for found in directories:
        if slugs[found.slug] > 1 and found.path in definitions:
            del definitions[found.path]
            found.errors.append(
                f'{found.path}: another directory has the slug {found.slug!r}'
            )
    return Snapshot(sha, directories, definitions)


async def sync(
    store: swarm_store.SwarmStore,
    ctx: Context,
    source: Row,
    author: str,
    wait: bool = True,
) -> None:
    """Sync a source and record the result on its row.

    A failed sync keeps ``head_sha`` and the directories of the last
    good sync, writes no draft, and sets ``sync_error``. The syncs of
    one source run one at a time, so that the last sync records both
    the newest drafts and their commit. With ``wait`` false, do nothing
    while another sync of the source runs.
    """
    async with store.source_lock(source['id'], wait) as conn:
        if conn is None:
            return
        # A sync that ran while this one waited changed the row.
        current = await store.locked_source(conn, source['id'])
        if current is None:
            return
        try:
            # One transaction: the drafts commit with the checkpoint that
            # records them, or not at all.
            async with conn.transaction():
                await _sync(store, conn, ctx, current, author)
        except SyncError as error:
            message = marketplaces.safe_text(str(error))
        except Exception:
            LOGGER.exception('source %s: the sync failed', current['id'])
            message = 'The sync failed with an internal error'
        else:
            return
        await store.set_source_sync(
            conn, current['id'], {'sync_error': message[:2000]}
        )


async def _sync(
    store: swarm_store.SwarmStore,
    conn: swarm_store.Conn,
    ctx: Context,
    source: Row,
    author: str,
) -> None:
    # A directory that failed with the old allowlist can pass now.
    same = source['allowed_marketplaces'] == ctx.allowed_marketplaces
    snapshot = await read(
        ctx,
        source['repository_url'],
        source['ref'],
        source['path'],
        source['head_sha'] if same else None,
        [SourceDirectory.model_validate(d) for d in source['directories']]
        if same
        else [],
    )
    # In slug order, the order of the slug locks of save_sourced.
    for found in sorted(snapshot.directories, key=lambda d: d.slug):
        if found.path not in snapshot.definitions:
            continue
        definition, size = snapshot.definitions[found.path]
        result, version = await store.save_sourced(
            conn,
            source,
            found.slug,
            swarm_store.Version(definition, {}, author),
            {
                'url': source['repository_url'],
                'commit_sha': snapshot.sha,
                'path': found.path,
                'tree_sha': found.tree_sha,
                'size': size,
            },
        )
        if result == 'source_gone':
            return  # A removed source records no sync.
        found.result, found.version = result, version
        if found.result == 'slug_in_use':
            found.errors.append(
                f'{found.path}: the org has a swarm {found.slug!r} that is '
                'not of this source'
            )
    await store.set_source_sync(
        conn,
        source['id'],
        {
            'sync_error': None,
            'head_sha': snapshot.sha,
            'directories': [d.model_dump() for d in snapshot.directories],
            'allowed_marketplaces': ctx.allowed_marketplaces,
        },
    )


# --- Versions in git ---------------------------------------------------


class _Files(typing.NamedTuple):
    """The files of a version, ``workflow.toml`` included: a key for
    each, equal when the content and the git mode are equal, the git
    mode of each file in git, and a reader."""

    keys: dict[str, str]
    modes: dict[str, str]
    read: abc.Callable[[str], abc.Awaitable[bytes | None]]


async def _files(readers: marketplaces.Readers, version: Row) -> _Files:
    """The files of a version: the rows of a version that Imbi owns
    (with the definition as JSON for ``workflow.toml``), or the git
    tree of the directory of a sourced version.

    Raises:
        SyncError: The git tree cannot be read.

    """
    if version['source_commit_sha'] is None:
        texts: dict[str, str] = {
            f['path']: f['content'] for f in version['files']
        }
        texts[WORKFLOW_FILE] = json.dumps(
            version['definition'], indent=2, sort_keys=True
        )

        async def read_text(path: str) -> bytes | None:
            text = texts.get(path)
            return None if text is None else text.encode()

        return _Files(texts, {}, read_text)
    url = version['source_url']
    blobs = [
        e
        for e in await _tree(readers, url, version['source_tree_sha'])
        if e.type == 'blob'
    ]
    read_file = marketplaces.bytes_reader(
        readers, url, version['source_commit_sha']
    )
    prefix = version['source_path'] + '/'

    async def read_git(path: str) -> bytes | None:
        return await read_file(prefix + path)

    return _Files(
        {e.path: f'{e.mode} {e.sha}' for e in blobs},
        {e.path: e.mode for e in blobs if e.mode},
        read_git,
    )


async def files(
    readers: marketplaces.Readers, version: Row
) -> dict[str, bytes]:
    """Return the files of a version but ``workflow.toml``, as
    ``{path: content}``. A file in git can be binary.

    Raises:
        SyncError: A file cannot be read.

    """
    found = await _files(readers, version)
    paths = [p for p in found.keys if p != WORKFLOW_FILE]
    texts = await _gather(found.read(p) for p in paths)
    for path, text in zip(paths, texts, strict=True):
        if text is None:
            raise SyncError(f'{path} not found')
    return {p: t for p, t in zip(paths, texts, strict=True) if t is not None}


async def paths(readers: marketplaces.Readers, version: Row) -> set[str]:
    """Return the paths of the files of a version but ``workflow.toml``.
    For a sourced version, read only the git tree, not the files.

    Raises:
        SyncError: The git tree cannot be read.

    """
    return set((await _files(readers, version)).keys) - {WORKFLOW_FILE}


def capabilities(definition: Row) -> list[str]:
    """What a definition lets a run do that a reviewer must see: the
    Python callables and shell commands that it runs, the repository
    settings that it changes, the plugins that it loads, and a push to
    the default branch. ``mcp_servers`` is refused by the validation.
    Empty for a stored definition that the models of today refuse (for
    example, a base version with a ``jira`` action), so that the diff
    of a sync still shows."""
    try:
        config = workflow.WorkflowConfiguration.model_validate(definition)
    except pydantic.ValidationError:
        return []
    found: set[str] = set()
    for action in config.actions:
        if isinstance(action, workflow.WorkflowCallableAction):
            found.add(f'Runs the Python callable {action.callable}')
        elif isinstance(action, workflow.WorkflowShellAction):
            found.add(f'Runs the shell command {action.command}')
        elif isinstance(action, workflow.WorkflowGitHubAction):
            found.add(f'Changes repository settings ({action.command})')
    for marketplace, plugin in validation.enabled_plugins(definition):
        found.add(f'Loads the plugin {plugin}@{marketplace}')
    if validation.pushes_default_branch(definition):
        found.add('Pushes to the default branch with no pull request')
    return sorted(found)


def _lines(data: bytes | None) -> list[str]:
    """Decode strictly, and split at LF only: not at U+2028 and the
    other breaks of :meth:`str.splitlines`.

    Raises:
        UnicodeDecodeError: The file is not UTF-8 text.

    """
    return io.StringIO((data or b'').decode(), newline='\n').readlines()


def _unified(path: str, before: bytes | None, after: bytes | None) -> str:
    """The unified diff of a file, or a line that says the file is
    binary."""
    if before == after:  # A mode-only change of a binary file.
        return ''
    try:
        old, new = _lines(before), _lines(after)
    except UnicodeDecodeError:
        return f'Binary files a/{path} and b/{path} differ\n'
    return ''.join(
        line
        if line.endswith('\n')
        else line + '\n\\ No newline at end of file\n'
        for line in difflib.unified_diff(old, new, f'a/{path}', f'b/{path}')
    )


def _mode_change(before: str | None, after: str | None) -> str:
    """The ``old mode``/``new mode`` lines of git for a mode change."""
    if before and after and before != after:
        return f'old mode {before}\nnew mode {after}\n'
    return ''


def _status(before: bytes | None, after: bytes | None) -> str:
    if before is None:
        return 'added'
    return 'removed' if after is None else 'changed'


async def _read_listed(found: _Files | None, path: str) -> bytes | None:
    """Read ``path``: ``None`` when ``found`` does not list it."""
    if found is None or path not in found.keys:
        return None
    if (text := await found.read(path)) is None:
        raise SyncError(f'{path} not found')
    return text


async def _read_pair(
    old: _Files | None, new: _Files, path: str
) -> tuple[bytes | None, bytes | None]:
    return await _read_listed(old, path), await _read_listed(new, path)


async def diff(
    readers: marketplaces.Readers, base_version: Row | None, head: Row
) -> Row:
    """Compare a version with ``base_version`` (``None``: no version).

    Return ``files`` (each file that changed, ``workflow.toml`` first,
    with ``status`` and a unified ``diff``) and ``capabilities`` (those of
    :func:`capabilities` for ``head``, with ``new`` when ``base_version``
    does not have it).

    Raises:
        SyncError: A git tree or a file cannot be read.

    """
    new = await _files(readers, head)
    old = await _files(readers, base_version) if base_version else None
    old_keys = old.keys if old else {}
    old_modes = old.modes if old else {}
    paths = [
        path
        for path in sorted(
            old_keys.keys() | new.keys.keys(),
            key=lambda p: (p != WORKFLOW_FILE, p),
        )
        if old_keys.get(path) != new.keys.get(path)
    ]
    pairs = await _gather(_read_pair(old, new, p) for p in paths)
    had = (
        set(capabilities(base_version['definition']))
        if base_version
        else set[str]()
    )
    return {
        'base_version': base_version['version'] if base_version else None,
        'files': [
            {
                'path': path,
                'status': _status(before, after),
                'diff': _mode_change(old_modes.get(path), new.modes.get(path))
                + _unified(path, before, after),
            }
            for path, (before, after) in zip(paths, pairs, strict=True)
        ],
        'capabilities': [
            {'label': label, 'new': label not in had}
            for label in capabilities(head['definition'])
        ],
    }
