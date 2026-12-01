"""Swarm sources: git repositories that hold swarm directories (ADR
0029, Sources).

A sync resolves the ref of a source to a commit, lists the tree at that
commit, and reads each ``<path>/<dir>/workflow.toml``. Each directory
that validates is a swarm: the slug is the directory name in lower
case, with ``_`` changed to ``-`` (the CLI rule). A new git tree SHA of
the directory makes a new draft version, which a person activates after
a review of :func:`diff`. The other files of a sourced version stay in
git.

The reads use the repository readers of the plugin marketplaces
(:mod:`imbi.api.harness.marketplaces`): each GitHub integration of the
organization, then a credential-free reader of a public repository.
"""

import difflib
import json
import posixpath
import re
import tomllib
import typing
from collections import abc

import pydantic

from imbi.api import harness
from imbi.api.harness import marketplaces, platform
from imbi.api.swarms import store as swarm_store
from imbi.api.swarms import validation
from imbi.common import graph
from imbi.common.plugins import base
from imbi.swarm.models import workflow

Row = swarm_store.Row

WORKFLOW_FILE = 'workflow.toml'
#: The name of the definition file before ``workflow.toml``.
OLD_FILE = 'config.toml'

SyncError = marketplaces.SyncError


class Directory(pydantic.BaseModel):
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


class Snapshot(typing.NamedTuple):
    sha: str
    directories: list[Directory]
    #: The definition and the size of each valid directory, by path.
    definitions: dict[str, tuple[Row, int]]


def slug_for(directory: str) -> str:
    """The slug of a swarm directory, as the CLI makes it."""
    return posixpath.basename(directory).lower().replace('_', '-')


async def resolve(
    readers: marketplaces.Readers, url: str, ref: str | None
) -> str:
    """Return the commit of ``ref``, or of the default branch.

    Raises:
        SyncError: No reader could resolve it.

    """

    async def read(
        handler: base.RepositoryReader,
        ctx: base.PluginContext,
        credentials: dict[str, str],
    ) -> str | None:
        if ref:
            return (
                await handler.resolve_committish(ctx, credentials, ref)
            ).sha
        refs = await handler.list_refs(ctx, credentials, kind='default')
        return refs[0].sha if refs else None

    return await marketplaces.read_repository(
        readers, url, read, f'ref {ref or "(default branch)"} not found'
    )


async def _tree(
    readers: marketplaces.Readers, url: str, sha: str
) -> list[base.TreeEntry]:
    async def read(
        handler: base.RepositoryReader,
        ctx: base.PluginContext,
        credentials: dict[str, str],
    ) -> list[base.TreeEntry]:
        return await handler.list_tree(ctx, credentials, sha)

    return await marketplaces.read_repository(
        readers, url, read, f'commit {sha} not found'
    )


def _parse(text: str, allowed_marketplaces: list[str]) -> Row | list[str]:
    """Return the validated definition, or the errors."""
    try:
        # As JSON: a TOML date becomes its text, as in a saved version.
        definition = json.loads(json.dumps(tomllib.loads(text), default=str))
    except tomllib.TOMLDecodeError as error:
        return [f'{WORKFLOW_FILE}: {error}']
    try:
        return validation.validate(definition, allowed_marketplaces)
    except validation.InvalidDefinition as error:
        return [f'{WORKFLOW_FILE}: {message}' for message in error.errors]


async def read(
    readers: marketplaces.Readers,
    url: str,
    ref: str | None,
    path: str,
    allowed_marketplaces: list[str],
) -> Snapshot:
    """Read and validate each swarm directory of a repository: each
    child directory of ``path`` with a ``workflow.toml``, or with only
    a ``config.toml`` (reported as an error).

    Raises:
        SyncError: The repository, the ref, or ``path`` cannot be read.

    """
    sha = await resolve(readers, url, ref)
    entries = await _tree(readers, url, sha)
    trees = {e.path: e for e in entries if e.type == 'tree'}
    blobs = {e.path: e for e in entries if e.type == 'blob'}
    root = path.strip('/')
    if root and root not in trees:
        raise SyncError(f'{root} is not a directory at {sha[:7]}')
    read_file = marketplaces.file_reader(readers, url, sha)
    directories: list[Directory] = []
    definitions: dict[str, tuple[Row, int]] = {}
    for dir_path, entry in sorted(trees.items()):
        if posixpath.dirname(dir_path) != root:
            continue
        found = Directory(
            path=dir_path, slug=slug_for(dir_path), tree_sha=entry.sha
        )
        definition_path = f'{dir_path}/{WORKFLOW_FILE}'
        if definition_path not in blobs:
            if f'{dir_path}/{OLD_FILE}' in blobs:
                found.errors.append(
                    f'{OLD_FILE}: rename it to {WORKFLOW_FILE}'
                )
                directories.append(found)
            continue
        directories.append(found)
        if not re.fullmatch(validation.SLUG_PATTERN, found.slug):
            found.errors.append(
                f'{dir_path}: the directory name does not make a valid '
                'slug (letters, digits, - and _)'
            )
        files = [e for p, e in blobs.items() if p.startswith(dir_path + '/')]
        found.errors.extend(
            f'{e.path}: the file is larger than 1 MiB'
            for e in files
            if (e.size or 0) > validation.MAX_FILE_BYTES
        )
        parsed = _parse(
            await read_file(definition_path) or '', allowed_marketplaces
        )
        if isinstance(parsed, list):
            found.errors.extend(parsed)
            continue
        size = len(json.dumps(parsed)) + sum(
            e.size or 0 for e in files if e.path != definition_path
        )
        if size > validation.MAX_VERSION_BYTES:
            found.errors.append(
                f'{dir_path}: the version is larger than 10 MiB'
            )
        if not found.errors:
            definitions[dir_path] = (parsed, size)
    return Snapshot(sha, directories, definitions)


async def test(
    db: graph.Graph,
    runners: harness.HarnessStore,
    org_slug: str,
    source: abc.Mapping[str, typing.Any],
) -> Snapshot:
    """Read and validate the directories of a source, and save nothing.

    ``source`` has ``organization_id``, ``repository_url``, ``ref``, and
    ``path``.

    Raises:
        SyncError: The repository, the ref, or the path cannot be read.

    """
    readers = await marketplaces.organization_readers(db, org_slug)
    _, config = await platform.load(runners, source['organization_id'])
    return await read(
        readers,
        source['repository_url'],
        source['ref'],
        source['path'],
        config.allowed_marketplaces,
    )


async def sync(
    db: graph.Graph,
    store: swarm_store.SwarmStore,
    runners: harness.HarnessStore,
    org_slug: str,
    source: Row,
    author: str,
) -> None:
    """Sync a source and record the result on its row.

    A failed sync keeps ``head_sha`` and the directories of the last
    good sync, and sets ``sync_error``.
    """
    try:
        snapshot = await test(db, runners, org_slug, source)
    except SyncError as error:
        await store.set_source_sync(
            source['id'], {'sync_error': str(error)[:2000]}
        )
        return
    for found in snapshot.directories:
        if found.path not in snapshot.definitions:
            continue
        definition, size = snapshot.definitions[found.path]
        found.result, found.version = await store.save_sourced(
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
        if found.result == 'slug_in_use':
            found.errors.append(
                f'{found.path}: the org has a swarm {found.slug!r} that is '
                'not of this source'
            )
    await store.set_source_sync(
        source['id'],
        {
            'sync_error': None,
            'head_sha': snapshot.sha,
            'directories': [d.model_dump() for d in snapshot.directories],
        },
    )


# --- Versions in git ---------------------------------------------------


class _Files(typing.NamedTuple):
    """The files of a version, ``workflow.toml`` included: a key for
    each, equal when the content is equal, and a reader."""

    keys: dict[str, str]
    read: abc.Callable[[str], abc.Awaitable[str | None]]


async def _files(readers: marketplaces.Readers, version: Row) -> _Files:
    """The files of a version: the rows of a version that Imbi owns
    (with the definition as JSON for ``workflow.toml``), or the git
    tree of a sourced version.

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

        async def read_text(path: str) -> str | None:
            return texts.get(path)

        return _Files(texts, read_text)
    url, sha = version['source_url'], version['source_commit_sha']
    prefix = version['source_path'] + '/'
    keys = {
        e.path.removeprefix(prefix): e.sha
        for e in await _tree(readers, url, sha)
        if e.type == 'blob' and e.path.startswith(prefix)
    }
    read_file = marketplaces.file_reader(readers, url, sha)

    async def read_git(path: str) -> str | None:
        return await read_file(prefix + path)

    return _Files(keys, read_git)


async def files(readers: marketplaces.Readers, version: Row) -> dict[str, str]:
    """Return the files of a version but ``workflow.toml``, as
    ``{path: content}``.

    Raises:
        SyncError: A file cannot be read.

    """
    found = await _files(readers, version)
    out: dict[str, str] = {}
    for path in found.keys:
        if path == WORKFLOW_FILE:
            continue
        text = await found.read(path)
        if text is None:
            raise SyncError(f'{path} not found')
        out[path] = text
    return out


def capabilities(definition: Row) -> list[str]:
    """What a definition lets a run do that a reviewer must see: the
    Python callables and shell commands that it runs, the repository
    settings that it changes, the plugins that it loads, and a push to
    the default branch. ``mcp_servers`` is refused by the validation."""
    config = workflow.WorkflowConfiguration.model_validate(definition)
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
    for name in config.plugins.marketplaces:
        found.add(f'Adds the plugin marketplace {name}')
    if validation.pushes_default_branch(definition):
        found.add('Pushes to the default branch with no pull request')
    return sorted(found)


def _status(before: str | None, after: str | None) -> str:
    if before is None:
        return 'added'
    return 'removed' if after is None else 'changed'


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
    changed: list[Row] = []
    for path in sorted(
        old_keys.keys() | new.keys.keys(),
        key=lambda p: (p != WORKFLOW_FILE, p),
    ):
        if old_keys.get(path) == new.keys.get(path):
            continue
        before = await old.read(path) if old and path in old_keys else None
        after = await new.read(path) if path in new.keys else None
        changed.append(
            {
                'path': path,
                'status': _status(before, after),
                'diff': ''.join(
                    difflib.unified_diff(
                        (before or '').splitlines(keepends=True),
                        (after or '').splitlines(keepends=True),
                        f'a/{path}',
                        f'b/{path}',
                    )
                ),
            }
        )
    had = (
        set(capabilities(base_version['definition']))
        if base_version
        else set[str]()
    )
    return {
        'base_version': base_version['version'] if base_version else None,
        'files': changed,
        'capabilities': [
            {'label': label, 'new': label not in had}
            for label in capabilities(head['definition'])
        ],
    }
