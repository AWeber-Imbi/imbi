"""
Apache AGE Database Interface

"""

import asyncio
import collections.abc
import dataclasses
import functools
import json
import logging
import re
import typing

import psycopg
import pydantic
from pgvector.psycopg import register_vector_async
from psycopg import rows, sql

from imbi.common import models, relational, settings
from imbi.common.graph import chunk, cypher, embeddings

LOGGER = logging.getLogger(__name__)

_AGTYPE_SUFFIX = re.compile(
    r'::(vertex|edge|path|numeric)$',
)

ModelT = typing.TypeVar('ModelT', bound=pydantic.BaseModel)
GraphModelT = typing.TypeVar(
    'GraphModelT',
    bound=models.GraphModel,
)
RunResultT = typing.TypeVar('RunResultT')


def trusted_sql(text: str) -> sql.SQL:
    """Return ``text`` as SQL.

    psycopg accepts only a literal string. The graph code builds some SQL
    at run time. Give this function only text that the caller escaped or
    that the code owns.

    """
    return sql.SQL(typing.cast('typing.Any', text))


class CypherExecute(typing.Protocol):
    """The ``execute`` function that :meth:`Graph.locked` gives its work.

    It has the signature of :meth:`Graph.execute`.
    """

    async def __call__(
        self,
        query_template: str,
        params: dict[str, typing.Any] | None = None,
        columns: list[str] | None = None,
        raw: bool = False,
    ) -> list[dict[str, typing.Any]]: ...


_IDENTIFIER_PATTERN = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')

#: AGE's message when the vertex or edge a statement is updating was
#: changed by a transaction that committed after the statement's
#: snapshot.  PostgreSQL's own updates re-read the row (EvalPlanQual)
#: and carry on; AGE has no such pass, so it reports the ``TM_Result``
#: code and fails the statement -- ``3`` is ``TM_Updated``.  Two writers
#: on one node is ordinary here (a webhook and the release-train
#: hydration both close out the same deployment), and the loser's write
#: is simply dropped, so the statement is retried.  AGE reports a row
#: lock it cannot take (``TM_BeingModified`` and kin) as "could not be
#: locked", which is the same race seen earlier.
_CONCURRENT_UPDATE_MESSAGES = (
    'Entity failed to be updated',
    'Entity could not be locked for updating',
)

#: Total attempts for a statement that keeps losing update races.
_CONCURRENT_UPDATE_ATTEMPTS = 3


def _is_concurrent_update(err: BaseException) -> bool:
    """Is *err* AGE refusing a write another writer got in first?"""
    return any(msg in str(err) for msg in _CONCURRENT_UPDATE_MESSAGES)


def _dollar_quote_tag(body: str) -> str:
    """Return a dollar-quote delimiter not present in *body*.

    PostgreSQL dollar quoting uses ``$tag$...$tag$``.  If the
    Cypher payload contains ``$$`` a static delimiter would let
    a crafted value escape the quoted string.  This picks the
    shortest safe tag.

    """
    tag = '$$'
    if tag not in body:
        return tag
    n = 0
    while True:
        tag = f'$q{n}$'
        if tag not in body:
            return tag
        n += 1


@functools.cache
def _cypher_string(value: str) -> str:
    """Quote *value* as a Cypher string literal."""
    escaped = value.replace('\\', '\\\\').replace("'", "\\'")
    return "'" + escaped + "'"


def _cypher_collection(value: typing.Any) -> str:
    """Render *value* as a Cypher literal, recursing into collections.

    Lists used to be rendered with :func:`json.dumps`, which is valid
    Cypher only while every element is a scalar.  A list of objects came
    out with JSON's double-quoted keys (``[{"label": ...}]``) and Cypher
    rejects those -- map keys are identifiers, not strings -- so writing
    e.g. an Organization's ``tag_formats`` raised a syntax error.  Build
    the literal ourselves instead, so nested maps get bare keys and
    nested strings get Cypher escaping.
    """
    if isinstance(value, str):
        return _cypher_string(value)
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'true' if value else 'false'
    if isinstance(value, list):
        items: list[typing.Any] = value
        return (
            '[' + ', '.join(_cypher_collection(item) for item in items) + ']'
        )
    if isinstance(value, dict):
        mapping: dict[typing.Any, typing.Any] = value
        pairs: list[str] = []
        for key, item in mapping.items():
            name = str(key)
            if not _IDENTIFIER_PATTERN.match(name):
                raise ValueError(
                    f'Cypher map key {name!r} is not a valid identifier'
                )
            pairs.append(f'{name}: {_cypher_collection(item)}')
        return '{' + ', '.join(pairs) + '}'
    return json.dumps(value)


def _embeddable_descriptors(
    node_type: type[pydantic.BaseModel],
) -> tuple[tuple[str, models.Embeddable], ...]:
    """Return ``(name, spec)`` tuples for embeddable fields.

    Cached per model class; model class field metadata is
    immutable after class creation.

    """
    result: list[tuple[str, models.Embeddable]] = []
    for name, info in node_type.model_fields.items():
        for md in info.metadata:
            if isinstance(md, models.Embeddable):
                result.append((name, md))
                break
    return tuple(result)


@functools.cache
def embeddable_node_types() -> tuple[type[models.GraphModel], ...]:
    """Every graph model that declares at least one ``Embeddable`` field.

    Derived from the model definitions rather than hand-listed, so a
    model that gains an ``Embeddable`` field is picked up by the
    reindex paths without a second place to update.  ``Node`` is
    excluded: it declares the shared ``name``/``description`` fields
    its subclasses inherit but is never itself a vertex label.
    Ordered by label for stable enumeration.

    """
    seen: dict[str, type[models.GraphModel]] = {}
    queue: list[type[models.GraphModel]] = [models.GraphModel]
    while queue:
        for subclass in queue.pop().__subclasses__():
            if subclass.__name__ in seen:
                continue
            queue.append(subclass)
            if subclass is models.Node:
                continue
            if _embeddable_descriptors(subclass):
                seen[subclass.__name__] = subclass
    return tuple(seen[label] for label in sorted(seen))


def _embeddable_fields(
    node: models.GraphModel,
) -> list[tuple[str, str | None, models.Embeddable]]:
    """Return ``(name, value, spec)`` for embeddable fields.

    Fields whose current value is ``None`` are included with
    a ``None`` value so callers can clean up stale embeddings.

    """
    result: list[tuple[str, str | None, models.Embeddable]] = []
    for name, spec in _embeddable_descriptors(type(node)):
        value = getattr(node, name)
        result.append(
            (
                name,
                str(value) if value is not None else None,
                spec,
            ),
        )
    return result


@functools.cache
def _edge_field_names(
    node_type: type[pydantic.BaseModel],
) -> frozenset[str]:
    """Return the set of edge field names for *node_type*.

    Cached per model class.  Used by ``_strip_edge_fields``
    to skip the per-call metadata walk.

    """
    names: list[str] = []
    for name, info in node_type.model_fields.items():
        for md in info.metadata:
            if isinstance(md, models.Edge):
                names.append(name)
                break
    return frozenset(names)


@functools.cache
def _has_required_edge_field(
    node_type: type[pydantic.BaseModel],
) -> bool:
    """Whether *node_type* has any required ``Edge``-annotated field.

    Cached per model class. Used by ``_row_to_model`` to skip a
    ``model_validate`` attempt that would always fail (e.g.
    ``Project.team``) and go directly to ``model_construct``.

    """
    for info in node_type.model_fields.values():
        if not info.is_required():
            continue
        if any(isinstance(md, models.Edge) for md in info.metadata):
            return True
    return False


def _strip_edge_fields(
    node_type: type[pydantic.BaseModel],
    props: dict[str, typing.Any],
) -> dict[str, typing.Any]:
    """Remove edge field keys from *props*.

    AGE vertices only contain scalar properties; edge fields
    are separate graph relationships.  Removing them lets
    ``model_construct`` supply the field default (e.g. ``[]``
    or ``None``) without type-validation conflicts.

    """
    for name in _edge_field_names(node_type):
        props.pop(name, None)
    return props


def parse_agtype(value: typing.Any) -> typing.Any:
    """Parse a single agtype value into a Python dict.

    AGE returns vertices as ``{...}::vertex`` strings.  This
    strips the suffix, parses the JSON, and extracts the
    ``properties`` dict when present.

    """
    if value is None or not isinstance(value, str):
        return value
    cleaned = _AGTYPE_SUFFIX.sub('', value)
    try:
        parsed = json.loads(cleaned)
    except (json.JSONDecodeError, TypeError):
        return value
    if isinstance(parsed, dict) and 'properties' in parsed:
        return parsed['properties']
    return parsed


class StatementMatchedNothing(Exception):
    """A batch statement that must return rows returned none."""


@dataclasses.dataclass(frozen=True, slots=True)
class SearchResult:
    """A vector search result with distance score."""

    node_label: str
    node_id: str
    attribute: str
    chunk_text: str
    distance: float


class Graph:
    """Wrapper around the PostgreSQL connection pool.

    Supports both Apache AGE Cypher queries and pgvector
    similarity search against the ``embeddings`` table.

    """

    def __init__(self) -> None:
        self.opened = False
        self.settings = settings.Postgres()
        self.pool = relational.create_pool(self._configure_connection)

    @staticmethod
    async def _configure_connection(
        conn: psycopg.AsyncConnection[typing.Any],
    ) -> None:
        """Set up each pool connection.

        AGE is loaded via ``shared_preload_libraries`` in
        ``postgresql.conf``, so ``LOAD 'age'`` is not needed.
        Only the search path must include ``ag_catalog``.
        pgvector types are registered for transparent
        ``vector`` column handling.

        """
        await conn.set_autocommit(True)
        await conn.execute(
            'SET search_path = ag_catalog, "$user", public',
        )
        await register_vector_async(conn)

    async def open(self) -> None:
        """Open the connection pool."""
        await self.pool.open()
        self.opened = True

    async def close(self) -> None:
        """Close the connection pool and release models."""
        await self.pool.close()
        embeddings.close()
        self.opened = False

    def _require_open(self) -> None:
        """Raise unless the pool has been opened.

        The pool is built with ``open=False``, so acquiring a
        connection from an unopened one blocks until ``PoolTimeout``
        rather than failing.  Every entry point that reaches the pool
        checks this first so the misuse surfaces immediately.

        """
        if not self.opened:
            raise RuntimeError('Graph pool is not open')

    # ----------------------------------------------------------
    # Graph CRUD
    # ----------------------------------------------------------

    async def create(
        self,
        node: GraphModelT,
    ) -> GraphModelT:
        """Create a node and its relationships in the graph."""
        await self._execute_batch(cypher.create(node))
        if _embeddable_descriptors(type(node)):
            await self._auto_embed(node)
        return node

    async def delete(self, node: models.GraphModel) -> None:
        """Delete a node, its relationships, and embeddings.

        The Cypher delete runs via AGE (requires autocommit),
        then embeddings are cleaned up on the same connection.

        """
        self._require_open()
        stmt = cypher.delete(node)

        async def run(conn: psycopg.AsyncConnection[typing.Any]) -> None:
            await self._execute_on(
                conn,
                stmt.cypher,
                stmt.params,
            )
            if _embeddable_descriptors(type(node)):
                await self._delete_embeddings_where(
                    conn,
                    node_label=type(node).__name__,
                    node_id=node.id,
                )

        await self._run_retrying_poisoned(run)

    @staticmethod
    def _row_to_model(
        node_type: type[ModelT],
        props: dict[str, typing.Any],
    ) -> ModelT:
        """Deserialize a vertex property dict into a model.

        Strips edge-field keys (stored as separate graph
        relationships, never on vertex data) then tries
        ``model_validate`` so field validators run.  On
        ``ValidationError`` (e.g. extra AGE metadata a
        validator rejects) falls back to ``model_construct``.

        """
        _strip_edge_fields(node_type, props)
        if _has_required_edge_field(node_type):
            # A required edge field (e.g. ``Project.team``) is never in
            # the stripped vertex props, so ``model_validate`` would
            # always raise. Skip straight to ``model_construct`` instead
            # of paying the validate cost and logging a noisy
            # ValidationError on every load.
            return node_type.model_construct(**props)
        try:
            return node_type.model_validate(props)
        except pydantic.ValidationError as exc:
            LOGGER.debug(
                'model_validate failed for %s; '
                'falling back to model_construct: %s',
                node_type.__name__,
                exc,
            )
            return node_type.model_construct(**props)

    async def match(
        self,
        node_type: type[ModelT],
        params: dict[str, typing.Any] | None = None,
        order_by: str | None = None,
    ) -> list[ModelT]:
        """Match nodes and return model instances.

        Deserialization prefers ``model_validate`` (so field
        validators run) and falls back to ``model_construct``
        when validation fails.

        """
        stmt = cypher.match(node_type, params, order_by)
        raw_rows = await self.execute(
            stmt.cypher,
            stmt.params,
        )
        results: list[ModelT] = []
        for row in raw_rows:
            for value in row.values():
                props = parse_agtype(value)
                if isinstance(props, dict):
                    results.append(
                        self._row_to_model(node_type, props),
                    )
        return results

    async def merge(
        self,
        node: GraphModelT,
        match_on: list[str] | None = None,
    ) -> GraphModelT:
        """Upsert a node and its relationships in the graph."""
        await self._execute_batch(
            cypher.merge(node, match_on),
        )
        if _embeddable_descriptors(type(node)):
            await self._auto_embed(node)
        return node

    # ----------------------------------------------------------
    # Vector search
    # ----------------------------------------------------------

    async def search(
        self,
        query: str,
        *,
        model_name: str = 'text',
        node_label: str | None = None,
        attribute: str | None = None,
        node_ids: collections.abc.Collection[str] | None = None,
        limit: int = 10,
        distance_threshold: float | None = None,
    ) -> list[SearchResult]:
        """Search for nodes by semantic similarity.

        Embeds *query* using the specified model, then
        performs a cosine similarity search against the
        ``embeddings`` table.  Results are ordered by
        distance (ascending = most similar).

        When *node_ids* is provided the search is restricted to those
        node ids in SQL (``node_id = ANY(...)``), so callers can scope
        results (e.g. to a single organization) without fetching and
        post-filtering a wider result set. An empty collection matches
        nothing.

        """
        self._require_open()
        vector = await embeddings.aembed_one(
            query,
            model_name,
        )
        vec = sql.Placeholder('vec')
        dims = embeddings.get_dimensions(model_name)
        distance = sql.SQL(
            '(embedding::vector({dims})) <=> ({vec}::vector({dims}))',
        ).format(
            dims=sql.Literal(dims),
            vec=vec,
        )
        params: dict[str, typing.Any] = {
            'vec': vector,
            'model': model_name,
            'limit': limit,
        }
        query_sql = sql.SQL(
            'SELECT node_label, node_id, attribute,'
            '       chunk_text,'
            '       {distance} AS distance'
            '  FROM public.embeddings'
            ' WHERE model_name = {model}'
        ).format(
            distance=distance,
            model=sql.Placeholder('model'),
        )
        if node_label is not None:
            params['label'] = node_label
            query_sql += sql.SQL(
                ' AND node_label = {label}',
            ).format(label=sql.Placeholder('label'))
        if attribute is not None:
            params['attribute'] = attribute
            query_sql += sql.SQL(
                ' AND attribute = {attribute}',
            ).format(attribute=sql.Placeholder('attribute'))
        if node_ids is not None:
            params['node_ids'] = list(node_ids)
            query_sql += sql.SQL(
                ' AND node_id = ANY({node_ids})',
            ).format(node_ids=sql.Placeholder('node_ids'))
        if distance_threshold is not None:
            params['threshold'] = distance_threshold
            query_sql += sql.SQL(
                ' AND {distance} <= {threshold}',
            ).format(
                distance=distance,
                threshold=sql.Placeholder('threshold'),
            )
        query_sql += sql.SQL(
            ' ORDER BY {distance} LIMIT {limit}',
        ).format(
            distance=distance,
            limit=sql.Placeholder('limit'),
        )
        async with self.pool.connection() as conn:
            async with conn.cursor(
                row_factory=rows.dict_row,
            ) as cur:
                await cur.execute(query_sql, params)
                result_rows = await cur.fetchall()
        return [
            SearchResult(
                node_label=r['node_label'],
                node_id=r['node_id'],
                attribute=r['attribute'],
                chunk_text=r['chunk_text'],
                distance=r['distance'],
            )
            for r in result_rows
        ]

    async def search_nodes(
        self,
        node_type: type[ModelT],
        query: str,
        *,
        model_name: str = 'text',
        limit: int = 10,
    ) -> list[ModelT]:
        """Search and return full node instances.

        Combines vector search with graph node retrieval.
        Results are deduplicated by ``id`` (multiple chunks
        from the same node may match).

        """
        # Over-fetch embedding rows so deduplication still
        # yields enough distinct nodes for the requested limit.
        chunk_multiplier = 5
        results = await self.search(
            query,
            model_name=model_name,
            node_label=node_type.__name__,
            limit=limit * chunk_multiplier,
        )
        node_ids = list(
            dict.fromkeys(r.node_id for r in results),
        )[:limit]
        if not node_ids:
            return []
        label = node_type.__name__
        id_list = ', '.join(f'{{{f"id{i}"}}}' for i in range(len(node_ids)))
        cypher_q = f'MATCH (n:{label}) WHERE n.id IN [{id_list}] RETURN n'
        params: dict[str, typing.Any] = {
            f'id{i}': nid for i, nid in enumerate(node_ids)
        }
        raw_rows = await self.execute(cypher_q, params)
        # Re-order to match the ranking from search()
        by_id: dict[str, ModelT] = {}
        for row in raw_rows:
            for value in row.values():
                props = parse_agtype(value)
                if isinstance(props, dict):
                    nid = props.get('id')
                    node = self._row_to_model(node_type, props)
                    if nid is not None:
                        by_id[nid] = node
        return [by_id[nid] for nid in node_ids if nid in by_id]

    # ----------------------------------------------------------
    # Auto-embedding
    # ----------------------------------------------------------

    async def embed_node(
        self,
        node: models.GraphModel,
        *,
        raise_on_error: bool = False,
    ) -> None:
        """(Re)generate the embeddings for *node*.

        ``create``/``merge``/``delete`` keep embeddings in sync on
        their own, but ``execute`` takes raw Cypher and has no model
        to inspect, so callers that write nodes that way must call
        this after the write.

        Failures are logged and swallowed like the automatic path,
        which suits a best-effort call alongside a graph write. Pass
        ``raise_on_error`` when the embedding *is* the job (a reindex)
        and a silent failure would be reported as success.

        """
        if raise_on_error:
            await self._embed_fields(node)
        else:
            await self._auto_embed(node)

    async def delete_node_embeddings(
        self,
        node_label: str,
        node_id: str,
    ) -> None:
        """Delete every embedding row for a node.

        The counterpart to ``embed_node`` for callers that delete
        nodes with raw Cypher instead of ``delete``.

        """
        self._require_open()
        async with self.pool.connection() as conn:
            await self._delete_embeddings_where(
                conn,
                node_label=node_label,
                node_id=node_id,
            )

    async def _auto_embed(self, node: models.GraphModel) -> None:
        """Generate and store embeddings for embeddable fields.

        Failures are logged but do not propagate — the graph
        write is the critical path.

        """
        try:
            await self._embed_fields(node)
        except Exception:  # noqa: BLE001
            LOGGER.warning(
                'Failed to auto-embed node %s (id=%s)',
                type(node).__name__,
                node.id,
                exc_info=True,
            )

    async def _embed_fields(self, node: models.GraphModel) -> None:
        """Write the embedding rows for a node's embeddable fields.

        A no-op when embedding is disabled or the model declares no
        embeddable fields.  Errors propagate; ``_auto_embed`` is the
        swallowing wrapper.

        Checks the pool the way ``search`` and ``delete_node_embeddings``
        do: the pool is built with ``open=False``, so acquiring a
        connection from an unopened one blocks until ``PoolTimeout``
        rather than failing.

        """
        self._require_open()
        embed_settings = settings.Embeddings()
        if not embed_settings.enabled:
            return
        fields = _embeddable_fields(node)
        if not fields:
            return
        node_label = type(node).__name__
        async with self.pool.connection() as conn:
            for attr, text, spec in fields:
                if text is None:
                    await self._delete_embeddings_where(
                        conn,
                        node_label=node_label,
                        node_id=node.id,
                        attribute=attr,
                    )
                    continue
                if spec.chunk:
                    chunks = list(
                        chunk.content(
                            spec.mimetype,
                            text,
                        ),
                    )
                else:
                    chunks = [text]
                vectors = await embeddings.aembed(
                    chunks,
                    spec.model_name,
                )
                await self._upsert_embeddings(
                    conn,
                    node_label,
                    node.id,
                    attr,
                    spec.model_name,
                    chunks,
                    vectors,
                )
                await self._delete_embeddings_where(
                    conn,
                    node_label=node_label,
                    node_id=node.id,
                    attribute=attr,
                    model_name=spec.model_name,
                    min_chunk_index=len(chunks),
                )

    @staticmethod
    async def _upsert_embeddings(
        conn: psycopg.AsyncConnection[typing.Any],
        node_label: str,
        node_id: str,
        attribute: str,
        model_name: str,
        chunks: list[str],
        vectors: list[list[float]],
    ) -> None:
        """Upsert embedding rows for a node's attribute."""
        query = (
            'INSERT INTO public.embeddings'
            '       (node_label, node_id, attribute,'
            '        chunk_index, model_name,'
            '        chunk_text, embedding)'
            ' VALUES (%(label)s, %(node_id)s,'
            '         %(attr)s, %(idx)s,'
            '         %(model)s, %(text)s,'
            '         %(vec)s)'
            ' ON CONFLICT (node_label, node_id,'
            '              attribute, chunk_index,'
            '              model_name)'
            ' DO UPDATE SET chunk_text = EXCLUDED.chunk_text,'
            '               embedding = EXCLUDED.embedding'
        )
        params_list = [
            {
                'label': node_label,
                'node_id': node_id,
                'attr': attribute,
                'idx': idx,
                'model': model_name,
                'text': text,
                'vec': vec,
            }
            for idx, (text, vec) in enumerate(
                zip(chunks, vectors, strict=True),
            )
        ]
        async with conn.cursor() as cur:
            await cur.executemany(query, params_list)

    @staticmethod
    async def _delete_embeddings_where(
        conn: psycopg.AsyncConnection[typing.Any],
        *,
        node_label: str,
        node_id: str,
        attribute: str | None = None,
        model_name: str | None = None,
        min_chunk_index: int | None = None,
    ) -> None:
        """Delete embedding rows matching the given filters.

        ``node_label`` and ``node_id`` are always required.  The
        remaining keyword arguments narrow the match:

        * ``attribute`` — restrict to one attribute.
        * ``model_name`` — restrict to one embedding model.
        * ``min_chunk_index`` — delete chunks with
          ``chunk_index >= min_chunk_index`` (used to prune
          stale trailing chunks after a re-embed).

        """
        conditions: list[sql.Composable] = [
            sql.SQL('node_label = {}').format(
                sql.Placeholder('node_label'),
            ),
            sql.SQL('node_id = {}').format(
                sql.Placeholder('node_id'),
            ),
        ]
        params: dict[str, typing.Any] = {
            'node_label': node_label,
            'node_id': node_id,
        }
        if attribute is not None:
            conditions.append(
                sql.SQL('attribute = {}').format(
                    sql.Placeholder('attribute'),
                ),
            )
            params['attribute'] = attribute
        if model_name is not None:
            conditions.append(
                sql.SQL('model_name = {}').format(
                    sql.Placeholder('model_name'),
                ),
            )
            params['model_name'] = model_name
        if min_chunk_index is not None:
            conditions.append(
                sql.SQL('chunk_index >= {}').format(
                    sql.Placeholder('min_chunk_index'),
                ),
            )
            params['min_chunk_index'] = min_chunk_index
        query = sql.SQL(
            'DELETE FROM public.embeddings WHERE {where}',
        ).format(where=sql.SQL(' AND ').join(conditions))
        await conn.execute(query, params)

    # ----------------------------------------------------------
    # Cypher execution
    # ----------------------------------------------------------

    async def _run_discarding_poisoned(
        self,
        run: collections.abc.Callable[
            [psycopg.AsyncConnection[typing.Any]],
            collections.abc.Awaitable[RunResultT],
        ],
    ) -> RunResultT:
        """Run *run* on a pooled connection; discard it on 42P01.

        AGE 1.7.0 backends corrupt their per-backend label cache
        under concurrent MERGE/DELETE load: a cached label name
        dangles into freed memory, and from then on every edge
        DELETE on that backend fails with ``UndefinedTable`` naming
        a garbage relation.  The backend never recovers, so the
        connection must not go back into the pool -- closing it
        inside the ``pool.connection()`` block makes the pool
        replace it instead of reusing it.

        """
        async with self.pool.connection() as conn:
            try:
                return await run(conn)
            except psycopg.errors.UndefinedTable:
                await conn.close()
                raise

    async def _run_on_fresh_connection(
        self,
        run: collections.abc.Callable[
            [psycopg.AsyncConnection[typing.Any]],
            collections.abc.Awaitable[RunResultT],
        ],
    ) -> RunResultT:
        """Run *run* on a new, unpooled connection, then close it.

        The poisoned-backend retry cannot take its second attempt from
        the pool: ``pool.connection()`` hands out an existing idle
        connection, and the concurrent load that poisons one backend
        routinely poisons its neighbours too, so the retry landed on
        another corrupt backend and failed the same way.  A connection
        opened here is a new backend with an empty label cache.

        """
        conn = await psycopg.AsyncConnection.connect(
            self.settings.session_url,
        )
        try:
            await self._configure_connection(conn)
            return await run(conn)
        finally:
            await conn.close()

    async def _run_retrying_poisoned(
        self,
        run: collections.abc.Callable[
            [psycopg.AsyncConnection[typing.Any]],
            collections.abc.Awaitable[RunResultT],
        ],
    ) -> RunResultT:
        """Run *run*, retrying on 42P01 or a lost update race.

        The retry cannot double a write: with autocommit on, a
        statement that raised committed nothing, and the batch path
        retries only after its transaction rolled back.  The 42P01
        retry runs on a fresh backend (see
        :meth:`_run_on_fresh_connection`), so a genuine
        ``UndefinedTable`` is the only kind that fails again and
        propagates.

        A concurrent-update failure (see
        :data:`_CONCURRENT_UPDATE_MESSAGES`) is retried on the same
        terms, up to :data:`_CONCURRENT_UPDATE_ATTEMPTS` attempts with
        a short backoff, and the connection is not discarded -- the
        backend is healthy, it just lost a race.  Each new attempt runs
        under a new snapshot, so it reads the row the winner wrote.

        """
        for attempt in range(1, _CONCURRENT_UPDATE_ATTEMPTS + 1):
            try:
                try:
                    return await self._run_discarding_poisoned(run)
                except psycopg.errors.UndefinedTable as err:
                    LOGGER.warning(
                        'graph query failed with UndefinedTable (%s); '
                        'discarded the connection and retrying once on '
                        'a fresh one',
                        err,
                    )
                    return await self._run_on_fresh_connection(run)
            except psycopg.errors.InternalError as err:
                if (
                    not _is_concurrent_update(err)
                    or attempt == _CONCURRENT_UPDATE_ATTEMPTS
                ):
                    raise
                LOGGER.warning(
                    'graph query lost an update race (%s); retry %d/%d',
                    err,
                    attempt,
                    _CONCURRENT_UPDATE_ATTEMPTS - 1,
                )
                await asyncio.sleep(0.05 * attempt)
        raise AssertionError('unreachable')  # pragma: no cover

    async def _execute_batch(
        self,
        statements: list[cypher.Statement],
        shared_lock: str | None = None,
    ) -> None:
        """Execute multiple statements in a single transaction.

        Ensures atomicity so that partial writes do not leave
        the graph in an inconsistent state.  The pool's
        ``configure`` sets autocommit to True; psycopg's
        ``conn.transaction()`` context manager temporarily
        suspends autocommit for the block and restores it on
        exit, committing on success and rolling back on
        exception.  Using the context manager means a rollback
        failure does not mask the original exception the way
        a manual ``try/except`` calling ``rollback()`` would.

        A statement with ``expect_rows`` set that returns no rows
        raises :class:`StatementMatchedNothing`, and the transaction
        rolls back.

        With ``shared_lock``, the transaction first takes a shared
        advisory lock on that key, so it waits for a holder of the
        exclusive lock (:meth:`locked_with_connection`) to commit.

        """
        self._require_open()

        async def run(conn: psycopg.AsyncConnection[typing.Any]) -> None:
            async with conn.transaction():
                if shared_lock is not None:
                    await conn.execute(
                        'SELECT pg_advisory_xact_lock_shared('
                        'hashtextextended(%s, 0))',
                        (shared_lock,),
                    )
                for stmt in statements:
                    found = await self._execute_on(
                        conn,
                        stmt.cypher,
                        stmt.params,
                    )
                    if stmt.expect_rows and not found:
                        raise StatementMatchedNothing(stmt.cypher)

        await self._run_retrying_poisoned(run)

    async def locked(
        self,
        key: str | collections.abc.Iterable[str],
        work: collections.abc.Callable[
            [CypherExecute], collections.abc.Awaitable[RunResultT]
        ],
    ) -> RunResultT:
        """Run *work* in one transaction under an advisory lock on *key*.

        *work* gets an ``execute`` function with the arguments of
        :meth:`execute`. Its queries run in the transaction. The lock
        is transaction-scoped (``pg_advisory_xact_lock``), so calls with
        the same *key* run one at a time. Each statement after the lock
        sees the commits of the calls before it. An exception in *work*
        rolls the transaction back and releases the lock.

        *key* can be several keys. Each is locked, in sorted order, so
        two calls that lock the same keys cannot deadlock.

        """
        return await self.locked_with_connection(
            key, lambda execute, _conn: work(execute)
        )

    async def locked_with_connection(
        self,
        key: str | collections.abc.Iterable[str],
        work: collections.abc.Callable[
            [CypherExecute, psycopg.AsyncConnection[typing.Any]],
            collections.abc.Awaitable[RunResultT],
        ],
    ) -> RunResultT:
        """Like :meth:`locked`, but *work* also gets the connection.

        Use the connection for plain SQL (the relational schemas are in
        the same database), so that it runs in the same transaction as
        the Cypher queries.

        """
        self._require_open()
        keys = sorted({key} if isinstance(key, str) else set(key))

        async def run(conn: psycopg.AsyncConnection[typing.Any]) -> RunResultT:
            async with conn.transaction():
                for one in keys:
                    await conn.execute(
                        'SELECT pg_advisory_xact_lock('
                        'hashtextextended(%s, 0))',
                        (one,),
                    )
                return await work(
                    functools.partial(self._execute_on, conn), conn
                )

        return await self._run_retrying_poisoned(run)

    @staticmethod
    def _cypher_param(value: typing.Any) -> sql.Composable:
        """Convert a Python value to a Cypher-safe SQL fragment.

        Parameters end up inside a ``$$``-quoted Cypher string,
        so they need Cypher escaping, not PostgreSQL escaping.
        ``sql.Literal`` doubles single quotes (``''``) which
        Cypher does not understand; Cypher uses ``\\'``.

        """
        if isinstance(value, sql.Composable):
            return value
        if isinstance(value, list):
            return trusted_sql(_cypher_collection(value))
        if isinstance(value, dict):
            value = json.dumps(value)
        if isinstance(value, str):
            return trusted_sql(_cypher_string(value))
        if value is None:
            return sql.SQL('null')
        if isinstance(value, bool):
            return trusted_sql('true' if value else 'false')
        return sql.Literal(value)

    def _build_cypher_sql(
        self,
        conn: psycopg.AsyncConnection[typing.Any],
        query_template: str,
        params: dict[str, typing.Any] | None = None,
        columns: list[str] | None = None,
        raw: bool = False,
    ) -> sql.Composed:
        """Build the full SQL for an AGE ``cypher()`` call.

        AGE's ``cypher()`` function requires the query as a
        dollar-quoted string constant (``$$...$$``), not a
        single-quoted literal or a ``$1`` placeholder.

        *columns* lists the names used in the ``AS (...)``
        clause.  Each name becomes an ``agtype`` column.
        Defaults to ``['n']`` for single-column returns.

        The rendered Cypher is assembled via ``sql.Composed``
        directly; it is never round-tripped through
        ``sql.SQL(resolved_string)``.  That round-trip used
        to re-interpret literal ``{`` / ``}`` in user data as
        placeholders, raising ``IndexError`` at format time.

        """
        columns = columns or ['n']
        col_def = sql.SQL(', ').join(
            sql.SQL('{c} agtype').format(
                c=sql.Identifier(c),
            )
            for c in columns
        )
        # ``sql.SQL.format`` parses the whole template, treating any
        # ``{...}`` as a placeholder and unescaping ``{{``/``}}`` to
        # ``{``/``}``. Templated callers rely on this: they double
        # their literal braces and reference params as ``{name}``.
        # Raw user Cypher (the admin workbench) uses single braces for
        # map literals (e.g. ``{name: 'x'}``) and must bypass the
        # formatter entirely so its braces pass through untouched.
        query: sql.Composable
        if raw:
            query = trusted_sql(query_template)
        else:
            literal_params = {
                k: self._cypher_param(v) for k, v in (params or {}).items()
            }
            query = trusted_sql(query_template).format(**literal_params)
        # Render once to pick a dollar-quote tag that cannot
        # appear in the Cypher body, then reuse the already
        # composed ``query`` directly.
        tag = _dollar_quote_tag(query.as_string(conn))
        return sql.Composed(
            [
                sql.SQL('SELECT * FROM cypher('),
                sql.Literal(self.settings.graph_name),
                sql.SQL(', '),
                trusted_sql(tag),
                query,
                trusted_sql(tag),
                sql.SQL(') AS ('),
                col_def,
                sql.SQL(')'),
            ],
        )

    async def _execute_on(
        self,
        conn: psycopg.AsyncConnection[typing.Any],
        query_template: str,
        params: dict[str, typing.Any] | None = None,
        columns: list[str] | None = None,
        raw: bool = False,
    ) -> list[dict[str, typing.Any]]:
        """Execute a single Cypher query on a connection."""
        cypher_sql = self._build_cypher_sql(
            conn,
            query_template,
            params,
            columns,
            raw,
        )
        async with conn.cursor(
            row_factory=rows.dict_row,
        ) as cursor:
            await cursor.execute(cypher_sql)
            return await cursor.fetchall()

    async def execute(
        self,
        query_template: str,
        params: dict[str, typing.Any] | None = None,
        columns: list[str] | None = None,
        raw: bool = False,
        conn: psycopg.AsyncConnection[typing.Any] | None = None,
    ) -> list[dict[str, typing.Any]]:
        """Wrap a Cypher query in SQL and execute it.

        Parameters in *params* are serialized via
        ``_cypher_param()`` using Cypher-compatible escaping
        and interpolated into *query_template* via
        ``sql.SQL.format()``.  Templated callers double their
        literal braces (``{{``/``}}``) and reference params as
        ``{name}``.

        Pass *raw* ``True`` to execute *query_template* as
        literal Cypher with no ``format()`` pass — required for
        arbitrary user-entered queries whose map literals use
        single braces.  *params* is ignored when *raw* is set.

        The Cypher query is wrapped in AGE's ``cypher()``
        function.  *columns* defines the ``AS (...)`` clause
        — pass one name per value in the Cypher ``RETURN``
        clause.  Defaults to ``['n']`` for single-column
        returns.

        Pass *conn* to run the query in the transaction of a caller's
        connection, which must have ``ag_catalog`` on its search path.
        The query then runs once, with no retry.

        """
        if conn is not None:
            return await self._execute_on(
                conn, query_template, params, columns, raw
            )
        self._require_open()

        async def run(
            conn: psycopg.AsyncConnection[typing.Any],
        ) -> list[dict[str, typing.Any]]:
            return await self._execute_on(
                conn,
                query_template,
                params,
                columns,
                raw,
            )

        return await self._run_retrying_poisoned(run)
