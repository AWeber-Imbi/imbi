"""Agent memory in Postgres (ADR 0036).

The ``memory`` schema holds markdown files about people, projects,
teams, and the organization, and one row for each edit of a file. The
rules of a file are in :mod:`imbi.api.memory.files`, and the subjects
of the paths in :mod:`imbi.api.memory.subjects`. The functions take and
return the paths that people and agents use, with the slug of a subject,
and a path that a person cannot use raises :class:`files.Invalid`.
"""

import asyncio
import contextlib
import datetime
import logging
import pathlib
import typing
import uuid
from collections import abc

import psycopg
from psycopg import rows
from psycopg.types import json as pg_json

from imbi.api.memory import files, subjects
from imbi.common import graph, models, relational
from imbi.common.graph import embeddings

LOGGER = logging.getLogger(__name__)

SCHEMA = 'memory'
SCHEMATA_PATH = pathlib.Path(__file__).parent / 'schemata.toml'

type Row = dict[str, typing.Any]
type Conn = psycopg.AsyncConnection[typing.Any]
#: Gets the file, or ``None`` when there is none, and returns the new
#: content, or ``None`` to delete the file.
type Change = abc.Callable[[Row | None], str | None]
#: The content, what its frontmatter says, and the trust of each line.
type _Result = tuple[str, files.Meta, list[str]]


class MemoryFile(models.GraphModel):
    """What ``public.embeddings`` has of a file. It is not a graph node.

    The text is cut by length and not by heading: the markdown chunker
    joins paragraphs with no space, and that breaks the exact words.

    The id is ``<file id>@<version>`` (:func:`node_id`), so a search
    uses only the text of the version that it gives the trust of.
    """

    content: typing.Annotated[str, models.Embeddable(chunk=True)]


def node_id(file_id: object, version: int) -> str:
    """The id of the search text of one version of a file."""
    return f'{file_id}@{version}'


#: The search text of a file, all versions.
_OF_FILE: typing.LiteralString = "split_part(node_id, '@', 1)"


class Author(typing.NamedTuple):
    """Who made an edit."""

    #: The email of a person, or the name of an agent or a workflow.
    name: str
    trust: files.Trust
    #: ``kind`` is ``person``, ``agent``, ``workflow``, or ``system``,
    #: with what names the session or the run.
    source: dict[str, typing.Any]


class Stale(ValueError):
    """The file is not the version that the caller read. The argument is
    the version now."""


class NotFound(LookupError):
    """There is no such file or revision."""


async def initialize() -> None:
    """Create the ``memory`` schema and its tables."""
    await relational.initialize(
        SCHEMA,
        relational.load_schemata(SCHEMATA_PATH),
        f'imbi.api.initialize.{SCHEMA}',
    )
    await relational.initialize_deleted_organizations()


@contextlib.asynccontextmanager
async def lifespan() -> abc.AsyncGenerator[None]:
    """Apply the schema on startup, and sweep."""
    from imbi.api import lifespans
    from imbi.api.memory import sweeper

    await initialize()
    db = lifespans.get_graph()
    if db is None:
        LOGGER.warning('Graph not ready; memory sweeper not started')
        yield
        return
    task = asyncio.create_task(sweeper.run(db))
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def fetch(
    db: graph.Graph,
    query: typing.LiteralString,
    params: dict[str, typing.Any] | None = None,
) -> list[Row]:
    """Return the rows of a query."""
    async with (
        db.pool.connection() as conn,
        conn.cursor(row_factory=rows.dict_row) as cursor,
    ):
        await cursor.execute(query, params)
        return await cursor.fetchall()


async def _one(
    conn: Conn, query: typing.LiteralString, params: tuple[object, ...]
) -> Row | None:
    async with conn.cursor(row_factory=rows.dict_row) as cursor:
        await cursor.execute(query, params)
        return await cursor.fetchone()


def _shape(row: Row, path: str) -> Row:
    """Return the row with the path that people use, and with what the
    frontmatter says."""
    meta = row['meta']
    return {
        **row,
        **meta,
        'path': path,
        'title': files.title(path, meta),
        'stale': files.is_stale(meta, now()),
        'trust': files.lowest(row['line_trust']),
    }


async def _visible(
    db: graph.Graph, org_id: str, found: list[Row]
) -> list[Row]:
    """Leave out the files of a subject that was deleted."""
    shown = await subjects.shown(db, org_id, {row['path'] for row in found})
    return [
        _shape(row, shown[row['path']])
        for row in found
        if row['path'] in shown
    ]


async def _folders(
    db: graph.Graph,
    org_id: str,
    folders: abc.Iterable[str],
    *,
    by_id: bool = False,
) -> list[str]:
    folders = [files.check_folder(folder) for folder in folders]
    found = await subjects.resolve_all(db, org_id, folders, by_id=by_id)
    return [stored for stored, _ in found.values()]


#: The file is in one of the folders, or is one of the files.
_IN: typing.LiteralString = (
    ' AND EXISTS (SELECT 1 FROM unnest(%(folders)s::text[]) AS p'
    " WHERE CASE WHEN p = '' OR right(p, 1) = '/'"
    ' THEN starts_with(f.path, p) ELSE f.path = p END)'
)


async def listing(
    db: graph.Graph,
    org_id: str,
    folders: abc.Iterable[str],
    *,
    by_id: bool = False,
) -> list[Row]:
    """Return the files in the folders, by path, without the content.
    ``by_id`` is for stored folders (see :func:`subjects.resolve_all`)."""
    found = await fetch(
        db,
        'SELECT f.id, f.path, f.meta, f.version, f.updated_at, f.line_trust'  # noqa: S608
        ' FROM memory.files AS f'
        ' WHERE f.organization_id = %(org)s AND f.content IS NOT NULL'
        + _IN
        + ' ORDER BY f.path',
        {
            'org': org_id,
            'folders': await _folders(db, org_id, folders, by_id=by_id),
        },
    )
    return await _visible(db, org_id, found)


_READ: typing.LiteralString = (
    'SELECT f.*, r.author, r.source FROM memory.files AS f'
    ' JOIN memory.revisions AS r'
    ' ON r.file_id = f.id AND r.version = f.version'
    ' WHERE f.organization_id = %(org)s AND f.content IS NOT NULL'
)


def index(folder: str, rows: list[Row]) -> str:
    """Return the ``index.md`` of a folder for the rows of
    :func:`listing`."""
    return files.index(
        folder, ((r['path'], r['meta'], r['trust']) for r in rows), now()
    )


async def read(
    db: graph.Graph, org_id: str, path: str, *, by_id: bool = False
) -> Row | None:
    """Return a file with its content, and the author of the last
    edit. ``by_id`` is for a stored path (see
    :func:`subjects.resolve_all`)."""
    stored, path = await subjects.resolve(
        db, org_id, files.check_path(path), by_id=by_id
    )
    found = await fetch(
        db,
        _READ + ' AND f.path = %(path)s',
        {'org': org_id, 'path': stored},
    )
    return _shape(found[0], path) if found else None


async def export(db: graph.Graph, org_id: str, folder: str) -> list[Row]:
    """Return each file of a folder as :func:`read` does."""
    found = await fetch(
        db,
        _READ + _IN + ' ORDER BY f.path',
        {'org': org_id, 'folders': await _folders(db, org_id, [folder])},
    )
    return await _visible(db, org_id, found)


async def edit(
    db: graph.Graph,
    org_id: str,
    path: str,
    change: Change,
    author: Author,
    version: int | None,
    *,
    by_id: bool = False,
    file_id: str | None = None,
) -> Row | None:
    """Write a revision of a file, and return the file, or ``None``
    after a delete. An edit that changes nothing makes no revision.

    ``version`` is the version that the caller read, and ``None`` when
    there was no file. ``file_id`` is the id of the file that the caller
    read: a slug that moves to another subject can give the path to
    another file with the same version. ``by_id`` is for a stored path,
    with the id of its subject (see :func:`subjects.resolve_all`).

    Raises:
        Stale: The file has another version, or it is not the file
            ``file_id``.
        files.Invalid: The result is not a valid memory file, or the
            author cannot edit the file.
        relational.OrganizationDeleted: The organization is gone.

    """

    def result(row: Row | None, deleted: Row | None) -> _Result | None:
        now = row['version'] if row else None
        if version != now or (
            row and file_id is not None and str(row['id']) != file_id
        ):
            raise Stale(now)
        text = change(row)
        if text is None:
            return None
        content, meta = files.parse(text)
        # A delete and a new create must not raise the trust of a line.
        old = row or deleted
        old_trust: list[str] = old['line_trust'] if old else []
        trust = files.trust_lines(
            files.lines_of(old['content']) if old else [],
            old_trust,
            files.lines_of(content),
            author.trust,
        )
        return content, meta, trust

    path = files.check_path(path)
    if version is None:
        await subjects.require_member(db, org_id, path)
    resolved = await subjects.resolve(db, org_id, path, by_id=by_id)
    return await _write(db, org_id, resolved, result, author)


async def revert(
    db: graph.Graph,
    org_id: str,
    path: str,
    version: int,
    author: Author,
) -> Row | None:
    """Undo one revision with a new revision. Lines that come back have
    the trust that they had. Return the file, or ``None`` when the undo
    deletes it.

    Raises:
        NotFound: There is no such revision.
        files.Conflict: Later edits changed the same lines.

    """
    # The write uses the same subject: its slug can change meanwhile.
    resolved = await subjects.resolve(db, org_id, files.check_path(path))
    stored = resolved[0]
    found = {
        row['version']: row
        for row in await fetch(
            db,
            'SELECT r.* FROM memory.revisions AS r'
            ' JOIN memory.files AS f ON f.id = r.file_id'
            ' WHERE f.organization_id = %(org)s AND f.path = %(path)s'
            ' AND r.version IN (%(version)s, %(version)s - 1)',
            {'org': org_id, 'path': stored, 'version': version},
        )
    }
    if version not in found:
        raise NotFound(f'{path} has no version {version}')

    def result(row: Row | None, _: Row | None) -> _Result | None:
        lines = files.undo(
            _lines(found.get(version - 1)),
            _lines(found[version]),
            _lines(row),
        )
        if not lines:
            return None
        content, meta = files.parse('\n'.join(text for text, _ in lines))
        return content, meta, [trust for _, trust in lines]

    return await _write(db, org_id, resolved, result, author)


def _lines(row: Row | None) -> list[files.Line]:
    if row is None:
        return []
    return list(
        zip(files.lines_of(row['content']), row['line_trust'], strict=True)
    )


async def _write(
    db: graph.Graph,
    org_id: str,
    resolved: tuple[str, str],
    change: abc.Callable[[Row | None, Row | None], _Result | None],
    author: Author,
) -> Row | None:
    """``resolved`` is the stored path and the path that people use,
    from :func:`subjects.resolve`."""
    stored_path, path = resolved
    files.check_author(path, author.trust, author.source['kind'])

    async def work(_: graph.CypherExecute, conn: Conn) -> Row | None:
        await relational.lock_organization_shared(conn, org_id)
        stored = await _one(
            conn,
            'SELECT f.*, r.author, r.source FROM memory.files AS f'
            ' JOIN memory.revisions AS r'
            ' ON r.file_id = f.id AND r.version = f.version'
            ' WHERE f.organization_id = %s AND f.path = %s'
            # A purge waits for this edit, or this edit finds no file.
            ' FOR UPDATE OF f',
            (org_id, stored_path),
        )
        current = stored if stored and stored['content'] is not None else None
        deleted = None
        if stored and not current:
            deleted = await _one(
                conn,
                'SELECT content, line_trust FROM memory.revisions'
                ' WHERE file_id = %s AND version = %s',
                (stored['id'], stored['version'] - 1),
            )
        # In a thread: the checks of a long file are slow.
        content, meta, line_trust = await asyncio.to_thread(
            change, current, deleted
        ) or (None, None, [])
        if content == (current['content'] if current else None):
            return current and _shape(current, path)
        file_id = stored['id'] if stored else uuid.uuid4()
        version = stored['version'] + 1 if stored else 1
        row = await _one(
            conn,
            'INSERT INTO memory.files (id, organization_id, path, content,'
            ' line_trust, meta, version) VALUES (%s, %s, %s, %s, %s, %s, %s)'
            ' ON CONFLICT (organization_id, path) DO UPDATE SET'
            ' content = excluded.content, line_trust = excluded.line_trust,'
            ' meta = excluded.meta, version = excluded.version,'
            ' updated_at = clock_timestamp() RETURNING *',
            (
                file_id,
                org_id,
                stored_path,
                content,
                line_trust,
                pg_json.Jsonb(meta.model_dump(mode='json') if meta else {}),
                version,
            ),
        )
        await conn.execute(
            'INSERT INTO memory.revisions (file_id, version, content,'
            ' line_trust, author, source, trust)'
            ' VALUES (%s, %s, %s, %s, %s, %s, %s)',
            (
                file_id,
                version,
                content,
                line_trust,
                author.name,
                pg_json.Jsonb(author.source),
                author.trust,
            ),
        )
        if row is None or content is None:
            await conn.execute(
                'DELETE FROM public.embeddings'  # noqa: S608
                ' WHERE node_label = %s AND ' + _OF_FILE + ' = %s',
                (MemoryFile.__name__, str(file_id)),
            )
            return None
        return {
            **_shape(row, path),
            'author': author.name,
            'source': author.source,
        }

    row = await db.locked_with_connection(
        f'memory:{org_id}:{stored_path}', work
    )
    if row:
        # ponytail: the writer waits for the model, a few milliseconds for
        # each 500 characters. Make it a background task if files get long.
        await reindex(db, str(row['id']))
    return row


async def revisions(
    db: graph.Graph,
    org_id: str,
    path: str,
    before: int | None,
    limit: int,
) -> list[Row]:
    """Return the revisions of a file, newest first, each with the
    content ``previous`` of the revision before it."""
    stored, _ = await subjects.resolve(db, org_id, files.check_path(path))
    return await fetch(
        db,
        'SELECT r.*, p.content AS previous FROM memory.revisions AS r'
        ' JOIN memory.files AS f ON f.id = r.file_id'
        ' LEFT JOIN memory.revisions AS p'
        ' ON p.file_id = r.file_id AND p.version = r.version - 1'
        ' WHERE f.organization_id = %(org)s AND f.path = %(path)s'
        ' AND (%(before)s::integer IS NULL OR r.version < %(before)s)'
        ' ORDER BY r.version DESC LIMIT %(limit)s',
        {'org': org_id, 'path': stored, 'before': before, 'limit': limit},
    )


async def purge(conn: Conn, org_id: str | None, folder: str) -> int:
    """Remove the files of a folder, or one file, with all their
    revisions and their search text. The path is a stored one, with the
    id of the subject. ``None`` is every organization.
    Return the number of files."""
    cursor = await conn.execute(
        'WITH gone AS (DELETE FROM memory.files AS f'  # noqa: S608
        ' WHERE (%(org)s::text IS NULL OR f.organization_id = %(org)s)'
        + _IN
        + ' RETURNING f.id),'
        ' chunks AS (DELETE FROM public.embeddings'
        ' WHERE node_label = %(label)s'
        ' AND ' + _OF_FILE + ' IN (SELECT id::text FROM gone))'
        ' SELECT count(*) FROM gone',
        {'org': org_id, 'folders': [folder], 'label': MemoryFile.__name__},
    )
    row = await cursor.fetchone()
    return row[0] if row else 0


# --- Search ------------------------------------------------------------


async def reindex(
    db: graph.Graph, file_id: str, *, raise_on_error: bool = False
) -> bool:
    """Make the search text of a file again from what is stored, and
    return whether the file is there."""
    try:
        found = await _content(db, file_id)
        embedded = None
        # Again after an edit or a purge while the model ran.
        while found and found != embedded:
            content, version = found
            await db.embed_node(
                MemoryFile(id=node_id(file_id, version), content=content),
                raise_on_error=raise_on_error,
            )
            embedded, found = found, await _content(db, file_id)
        # The text of other versions, or all of it after a purge.
        async with db.pool.connection() as conn:
            await conn.execute(
                'DELETE FROM public.embeddings'  # noqa: S608
                ' WHERE node_label = %s AND ' + _OF_FILE + ' = %s'
                ' AND node_id IS DISTINCT FROM %s',
                (
                    MemoryFile.__name__,
                    file_id,
                    found and node_id(file_id, found[1]),
                ),
            )
        return found is not None
    except Exception:
        if raise_on_error:
            raise
        LOGGER.warning('No search text for %s', file_id, exc_info=True)
        return False


async def _content(db: graph.Graph, file_id: str) -> tuple[str, int] | None:
    """Return the search text of a file and its version. The search text
    is the title, the description, and the tags in place of the
    frontmatter, then the body."""
    found = await fetch(
        db,
        'SELECT path, content, meta, version FROM memory.files'
        ' WHERE id = %(id)s::uuid AND content IS NOT NULL'
        # A purge in progress finishes first, so the reindex finds no
        # file and removes the text that it wrote.
        ' FOR SHARE',
        {'id': file_id},
    )
    if not found:
        return None
    version = found[0].pop('version')
    return files.search_text(**found[0]), version


async def file_ids(db: graph.Graph) -> list[str]:
    """Return the id of every file, for the search-reindex operation."""
    found = await fetch(
        db,
        'SELECT id::text AS id FROM memory.files WHERE content IS NOT NULL',
        {},
    )
    return [row['id'] for row in found]


# ponytail: an exact scan of the chunks that the caller can read, not
# the HNSW index: the index finds the nearest chunks of all nodes first,
# so a filter after it can leave none. An organization with more than
# about 100,000 chunks needs an iterative index scan (pgvector 0.8) and
# a full text index.
_SEARCH: typing.LiteralString = (
    'WITH chunks AS MATERIALIZED (SELECT f.id, f.path, f.meta, f.line_trust,'  # noqa: S608
    ' f.version, f.updated_at, e.chunk_text,'
    ' e.embedding <=> %(vector)s::vector AS distance,'
    " ts_rank(to_tsvector('english', e.chunk_text), q.words) AS words"
    ' FROM memory.files AS f JOIN public.embeddings AS e'
    ' ON e.node_label = %(label)s'
    " AND e.node_id = f.id::text || '@' || f.version"
    ' AND e.model_name = %(model)s'
    # Any of the words, and not all of them: the text can be a question.
    " CROSS JOIN (SELECT replace(plainto_tsquery('english', %(text)s)::text,"
    " ' & ', ' | ')::tsquery AS words) AS q"
    ' WHERE f.organization_id = %(org)s AND f.content IS NOT NULL'
    + _IN
    + '), ranked AS (SELECT *,'
    ' rank() OVER (ORDER BY distance) AS by_meaning,'
    ' rank() OVER (ORDER BY words DESC) AS by_words FROM chunks),'
    # Reciprocal rank fusion, with its usual constant.
    ' scored AS (SELECT DISTINCT ON (id) id, path, meta, line_trust,'
    ' version, updated_at,'
    ' chunk_text, distance, 1.0 / (60 + by_meaning)'
    ' + CASE WHEN words > 0 THEN 1.0 / (60 + by_words) ELSE 0 END AS score'
    ' FROM ranked ORDER BY id, score DESC)'
    ' SELECT * FROM scored ORDER BY score DESC, path LIMIT %(limit)s'
)


async def search(
    db: graph.Graph,
    org_id: str,
    folders: abc.Iterable[str],
    text: str,
    limit: int = 10,
    *,
    by_id: bool = False,
) -> list[Row]:
    """Return the files that match ``text`` by meaning or by words, the
    best first, each with its best chunk. ``by_id`` is for stored
    folders (see :func:`subjects.resolve_all`)."""
    model = embeddings.default_model()
    vector = await embeddings.aembed_one(text, model)
    found = await fetch(
        db,
        _SEARCH,
        {
            'vector': str(vector),
            'model': model,
            'label': MemoryFile.__name__,
            'text': text,
            'org': org_id,
            'folders': await _folders(db, org_id, folders, by_id=by_id),
            'limit': limit,
        },
    )
    return await _visible(db, org_id, found)


#: The largest cosine distance between two texts that say nearly the same.
SIMILAR_DISTANCE = 0.25


async def similar(
    db: graph.Graph,
    org_id: str,
    folders: abc.Iterable[str],
    path: str,
    text: str,
) -> str | None:
    """Return the path of another file with text that is similar, if
    there is one. An error is not important: the write is done."""
    try:
        stored, _ = await subjects.resolve(db, org_id, path)
        model = embeddings.default_model()
        vector = await embeddings.aembed_one(text[:2000], model)
        found = await fetch(
            db,
            'SELECT f.path, f.meta, f.line_trust,'  # noqa: S608
            ' e.embedding <=> %(vector)s::vector AS distance'
            ' FROM memory.files AS f JOIN public.embeddings AS e'
            ' ON e.node_label = %(label)s'
            " AND e.node_id = f.id::text || '@' || f.version"
            ' AND e.model_name = %(model)s'
            ' WHERE f.organization_id = %(org)s AND f.content IS NOT NULL'
            ' AND f.path <> %(path)s' + _IN + ' ORDER BY distance LIMIT 1',
            {
                'vector': str(vector),
                'model': model,
                'label': MemoryFile.__name__,
                'org': org_id,
                'path': stored,
                'folders': await _folders(db, org_id, folders),
            },
        )
        near = [row for row in found if row['distance'] <= SIMILAR_DISTANCE]
        shown = await _visible(db, org_id, near)
    except Exception:  # noqa: BLE001
        LOGGER.warning('The search for similar text failed', exc_info=True)
        return None
    return shown[0]['path'] if shown else None


def now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)
