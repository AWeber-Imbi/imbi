"""Initialize the graph database based on schemata.toml."""

import logging
import pathlib
import tomllib
import typing

import psycopg
from psycopg import sql

from imbi.common import settings
from imbi.common.graph import client

LOGGER = logging.getLogger(__name__)


async def initialize() -> None:
    """Initialize the graph database based on schemata.toml."""
    postgres = settings.Postgres()

    path = pathlib.Path(__file__).parent / 'schemata.toml'
    schemata = tomllib.loads(path.read_text())

    async with await psycopg.AsyncConnection.connect(
        postgres.session_url,
        autocommit=True,
    ) as conn:
        await conn.execute(
            'SET search_path = ag_catalog, "$user", public',
        )
        # Services that start together run this DDL at the same time,
        # and concurrent CREATE OR REPLACE FUNCTION fails with "tuple
        # concurrently updated".  The lock is session level on this
        # unpooled connection, so closing the connection releases it.
        await conn.execute(
            'SELECT pg_advisory_lock('
            "hashtextextended('imbi.graph.initialize', 0))",
        )
        async with conn.cursor() as cursor:
            await _create_extensions(cursor, schemata)
            await _create_graph(cursor, postgres.graph_name)
            await _create_vlabels(
                cursor,
                postgres.graph_name,
                schemata,
            )
            await _backfill_org_id(cursor, postgres.graph_name, schemata)
            await _drop_retired_indexes(
                cursor,
                postgres.graph_name,
                schemata,
            )
            await _create_vlabel_indexes(
                cursor,
                postgres.graph_name,
                schemata,
            )
            await _create_gin_indexes(
                cursor,
                postgres.graph_name,
                schemata,
            )
            await _create_embeddings_table(
                cursor,
                schemata,
            )
            await _create_functions(cursor, schemata)
            await _schedule_cron_jobs(
                cursor,
                postgres.graph_name,
                schemata,
            )


async def _schedule_cron_jobs(
    cursor: psycopg.AsyncCursor[typing.Any],
    graph_name: str,
    schemata: dict[str, typing.Any],
) -> None:
    """Schedule the ``cron_jobs`` of the schemata with pg_cron.

    ``cron.schedule`` with a job name replaces the job of that name of
    this role, so a restart, or a change of schedule or command, does
    not add a job. The replace updates the schedule, command and
    database only, and keeps the jobid and the active flag (pg_cron 1.6
    ScheduleCronJob).
    ``{schema}`` in a command is the graph schema. A role that cannot
    run ``cron.schedule``, or a database without pg_cron, gets a
    warning and no jobs.

    """
    jobs = schemata.get('cron_jobs', [])
    if not jobs:
        return
    # to_regprocedure gives NULL, not an error, when pg_cron is absent.
    # It raises an error when the role has no USAGE on schema cron.
    try:
        await cursor.execute(
            "SELECT has_function_privilege(p, 'EXECUTE')"
            "  FROM to_regprocedure('cron.schedule(text, text, text)') AS p"
            ' WHERE p IS NOT NULL',
        )
        row = await cursor.fetchone()
    except psycopg.errors.InsufficientPrivilege:
        row = None
    if row is None or not row[0]:
        LOGGER.warning(
            'pg_cron is not installed or this role cannot run'
            ' cron.schedule; pg_cron jobs %s are not scheduled',
            ', '.join(job['name'] for job in jobs),
        )
        return
    schema = sql.Identifier(graph_name).as_string(cursor)
    for job in jobs:
        await cursor.execute(
            'SELECT cron.schedule(%s, %s, %s)',
            (
                job['name'],
                job['schedule'],
                job['command'].replace('{schema}', schema),
            ),
        )


async def _create_extensions(
    cursor: psycopg.AsyncCursor[typing.Any],
    schemata: dict[str, typing.Any],
) -> None:
    for ext in schemata.get('extensions', []):
        await cursor.execute(
            sql.SQL(
                'CREATE EXTENSION IF NOT EXISTS {ext}',
            ).format(ext=sql.Identifier(ext['name'])),
        )


async def _create_graph(
    cursor: psycopg.AsyncCursor[typing.Any],
    graph_name: str,
) -> None:
    result = await cursor.execute(
        sql.SQL(
            'SELECT 1 FROM ag_catalog.ag_graph WHERE name = {name}',
        ).format(name=sql.Literal(graph_name)),
    )
    if await result.fetchone():
        return
    LOGGER.info('Creating graph %s', graph_name)
    await cursor.execute(
        sql.SQL(
            'SELECT ag_catalog.create_graph({name})',
        ).format(name=sql.Literal(graph_name)),
    )


async def _create_vlabels(
    cursor: psycopg.AsyncCursor[typing.Any],
    graph_name: str,
    schemata: dict[str, typing.Any],
) -> None:
    for vlabel in schemata.get('vlabels', {}).get('name', []):
        exists = await cursor.execute(
            sql.SQL(
                'SELECT 1'
                '  FROM ag_catalog.ag_label'
                ' WHERE name = {vlabel}'
                '   AND graph = ('
                '        SELECT graphid'
                '          FROM ag_catalog.ag_graph'
                '         WHERE name = {graph})',
            ).format(
                vlabel=sql.Literal(vlabel),
                graph=sql.Literal(graph_name),
            ),
        )
        if await exists.fetchone():
            continue
        LOGGER.info(
            'Creating vlabel %s.%s',
            graph_name,
            vlabel,
        )
        await cursor.execute(
            sql.SQL(
                'SELECT ag_catalog.create_vlabel({graph}, {vlabel})',
            ).format(
                graph=sql.Literal(graph_name),
                vlabel=sql.Literal(vlabel),
            ),
        )


def _index_name(idx: dict[str, typing.Any]) -> str:
    """The name of a ``vlabel_indexes`` entry of the schemata."""
    parts = [idx['vlabel'].lower(), *(a.lower() for a in idx['attributes'])]
    if idx.get('unique', False):
        parts.append('unique')
    return '_'.join([*parts, 'idx'])


async def _backfill_org_id(
    cursor: psycopg.AsyncCursor[typing.Any],
    graph_name: str,
    schemata: dict[str, typing.Any],
) -> None:
    """Copy the organization id onto nodes that do not have it.

    A label whose slugs are unique per organization has a unique
    ``(org_id, slug)`` index. Its nodes created before that index have
    no ``org_id``. This must run before the index is built, so it runs
    for a label only while its index does not exist. A normal restart
    does not scan the nodes.

    """
    for idx in schemata.get('vlabel_indexes', []):
        if not idx.get('unique') or idx['attributes'] != ['org_id', 'slug']:
            continue
        await cursor.execute(
            'SELECT 1 FROM pg_indexes'
            ' WHERE schemaname = %s AND indexname = %s',
            (graph_name, _index_name(idx)),
        )
        if await cursor.fetchone() is not None:
            continue
        if idx['vlabel'] == 'ServiceAccount':
            await backfill_service_account_org_id(cursor, graph_name)
            continue
        await cursor.execute(
            sql.SQL(
                'SELECT * FROM cypher({graph}, $$'
                ' MATCH (n:{label})-[:BELONGS_TO]->(o:Organization)'
                ' WHERE n.org_id IS NULL SET n.org_id = o.id'
                ' $$) AS (n agtype)',
            ).format(
                graph=sql.Literal(graph_name), label=sql.SQL(idx['vlabel'])
            ),
        )


async def backfill_service_account_org_id(
    cursor: psycopg.AsyncCursor[typing.Any],
    graph_name: str,
) -> None:
    """Give ``org_id`` to the service accounts made before it existed.

    A service account is a member (``MEMBER_OF``) of organizations, not
    a node that ``BELONGS_TO`` one. An account that is a member of
    exactly one organization gets the id of that organization. An
    internal service account, or an account in more than one
    organization, gets none: only a platform operator manages it.

    """
    # A top-level import is circular: the permissions module imports
    # the graph package, which imports this module.
    from imbi.common.auth import permissions

    internal = sql.SQL(', ').join(
        sql.Literal(slug) for slug in sorted(permissions.INTERNAL_ACCOUNTS)
    )
    await cursor.execute(
        sql.SQL(
            'SELECT * FROM cypher({graph}, $$'
            ' MATCH (n:ServiceAccount)-[:MEMBER_OF]->(o:Organization)'
            ' WHERE n.org_id IS NULL AND NOT n.slug IN [{internal}]'
            ' WITH n, collect(o.id) AS orgs WHERE size(orgs) = 1'
            ' SET n.org_id = orgs[0]'
            ' $$) AS (n agtype)',
        ).format(graph=sql.Literal(graph_name), internal=internal),
    )


async def _drop_retired_indexes(
    cursor: psycopg.AsyncCursor[typing.Any],
    graph_name: str,
    schemata: dict[str, typing.Any],
) -> None:
    """Drop the indexes that a later schema replaced."""
    for idx_name in schemata.get('retired_indexes', []):
        await cursor.execute(
            sql.SQL('DROP INDEX IF EXISTS {schema}.{idx_name}').format(
                schema=sql.Identifier(graph_name),
                idx_name=sql.Identifier(idx_name),
            ),
        )


async def _create_vlabel_indexes(
    cursor: psycopg.AsyncCursor[typing.Any],
    graph_name: str,
    schemata: dict[str, typing.Any],
) -> None:
    for idx in schemata.get('vlabel_indexes', []):
        vlabel = idx['vlabel']
        attrs = idx['attributes']
        unique = idx.get('unique', False)
        # A missing property is SQL NULL, and two NULLs are distinct in
        # a unique index unless this is set.
        nulls_not_distinct = idx.get('nulls_not_distinct', False)

        idx_name = _index_name(idx)

        cols = sql.SQL(', ').join(
            sql.SQL(
                'ag_catalog.agtype_access_operator('
                'properties, \'"{}"\'::agtype)',
            ).format(client.trusted_sql(attr))
            for attr in attrs
        )

        if unique:
            await _assert_no_duplicates(
                cursor, graph_name, vlabel, attrs, idx_name, cols
            )

        unique_clause = sql.SQL('UNIQUE ') if unique else sql.SQL('')
        nulls_clause = (
            sql.SQL(' NULLS NOT DISTINCT')
            if nulls_not_distinct
            else sql.SQL('')
        )

        await cursor.execute(
            sql.SQL(
                'CREATE {unique}INDEX IF NOT EXISTS'
                ' {idx_name} ON {schema}.{table} ({cols}){nulls}',
            ).format(
                unique=unique_clause,
                nulls=nulls_clause,
                idx_name=sql.Identifier(idx_name),
                schema=sql.Identifier(graph_name),
                table=sql.Identifier(vlabel),
                cols=cols,
            ),
        )


async def _create_gin_indexes(
    cursor: psycopg.AsyncCursor[typing.Any],
    graph_name: str,
    schemata: dict[str, typing.Any],
) -> None:
    """Give each label of ``vlabel_gin_indexes`` a GIN index on its properties.

    A Cypher map pattern such as ``(t:TokenMetadata {jti: $jti})``
    compiles to ``properties @> '{"jti": ...}'``. A btree index of
    ``vlabel_indexes`` cannot serve that containment filter, so without
    this index each such lookup reads the whole label table.

    """
    for vlabel in schemata.get('vlabel_gin_indexes', []):
        await cursor.execute(
            sql.SQL(
                'CREATE INDEX IF NOT EXISTS {idx_name} ON {schema}.{table}'
                ' USING gin (properties ag_catalog.gin_agtype_ops)',
            ).format(
                idx_name=sql.Identifier(f'{vlabel.lower()}_properties_gin'),
                schema=sql.Identifier(graph_name),
                table=sql.Identifier(vlabel),
            ),
        )


async def _assert_no_duplicates(
    cursor: psycopg.AsyncCursor[typing.Any],
    graph_name: str,
    vlabel: str,
    attrs: list[str],
    idx_name: str,
    cols: sql.Composable,
) -> None:
    """Fail with a clear message when a new unique index cannot build.

    ``CREATE UNIQUE INDEX`` fails with a bare unique violation when
    existing rows repeat a value, for example when a schema change
    makes slugs unique across the install that were unique only per
    organization. The check runs only while the index does not exist,
    so a normal restart does not scan the table.

    Raises:
        RuntimeError: Rows repeat the indexed values.

    """
    await cursor.execute(
        'SELECT 1 FROM pg_indexes WHERE schemaname = %s AND indexname = %s',
        (graph_name, idx_name),
    )
    if await cursor.fetchone() is not None:
        return
    # A unique index treats NULLs as distinct, so they are not counted.
    not_null = sql.SQL(' AND ').join(
        sql.SQL(
            'ag_catalog.agtype_access_operator('
            'properties, \'"{}"\'::agtype) IS NOT NULL',
        ).format(client.trusted_sql(attr))
        for attr in attrs
    )
    await cursor.execute(
        sql.SQL(
            'SELECT {cols}, count(*) FROM {schema}.{table}'
            ' WHERE {not_null} GROUP BY {cols}'
            ' HAVING count(*) > 1 LIMIT 10',
        ).format(
            cols=cols,
            schema=sql.Identifier(graph_name),
            table=sql.Identifier(vlabel),
            not_null=not_null,
        ),
    )
    duplicates = await cursor.fetchall()
    if not duplicates:
        return
    values = '; '.join(
        ', '.join(str(value) for value in row[:-1]) + f' ({row[-1]} rows)'
        for row in duplicates
    )
    raise RuntimeError(
        f'Cannot create unique index {idx_name}: {vlabel} rows repeat '
        f'({", ".join(attrs)}): {values}. Rename or remove the duplicates, '
        'then restart.'
    )


async def _create_embeddings_table(
    cursor: psycopg.AsyncCursor[typing.Any],
    schemata: dict[str, typing.Any],
) -> None:
    embed_conf = schemata.get('embeddings')
    if not embed_conf:
        return

    table = sql.SQL(embed_conf['table'])
    columns = embed_conf['columns']
    pk_cols = embed_conf['primary_key']['columns']

    col_defs = sql.SQL(', ').join(
        sql.SQL('{name} {type}').format(
            name=sql.Identifier(name),
            type=sql.SQL(col_type),
        )
        for name, col_type in columns.items()
    )

    pk_def = sql.SQL(
        'PRIMARY KEY ({cols})',
    ).format(
        cols=sql.SQL(', ').join(sql.Identifier(c) for c in pk_cols),
    )

    await cursor.execute(
        sql.SQL(
            'CREATE TABLE IF NOT EXISTS {table} ({col_defs}, {pk_def})',
        ).format(
            table=table,
            col_defs=col_defs,
            pk_def=pk_def,
        ),
    )

    # Standard B-tree indexes
    for idx in embed_conf.get('indexes', []):
        idx_cols = sql.SQL(', ').join(
            sql.Identifier(c) for c in idx['columns']
        )
        await cursor.execute(
            sql.SQL(
                'CREATE INDEX IF NOT EXISTS {name} ON {table} ({cols})',
            ).format(
                name=sql.Identifier(idx['name']),
                table=table,
                cols=idx_cols,
            ),
        )

    # HNSW vector index — dimensions and model_name from settings
    hnsw = embed_conf.get('hnsw_index')
    if hnsw:
        embed_settings = settings.Embeddings()
        model_name = embed_settings.default_model
        model_conf = embed_settings.models.get(model_name)
        if not model_conf:
            LOGGER.warning(
                'Skipping HNSW index %s: model %r not configured',
                hnsw['name'],
                model_name,
            )
        else:
            await cursor.execute(
                sql.SQL(
                    'CREATE INDEX IF NOT EXISTS {name}'
                    ' ON {table}'
                    ' USING hnsw'
                    ' ((embedding::vector({dims}))'
                    ' {ops})'
                    ' WHERE model_name = {model}',
                ).format(
                    name=sql.Identifier(hnsw['name']),
                    table=table,
                    dims=sql.Literal(model_conf.dimensions),
                    ops=sql.SQL(hnsw['ops']),
                    model=sql.Literal(model_name),
                ),
            )


async def _create_functions(
    cursor: psycopg.AsyncCursor[typing.Any],
    schemata: dict[str, typing.Any],
) -> None:
    for func in schemata.get('functions', []):
        await cursor.execute(
            sql.SQL(
                'CREATE OR REPLACE FUNCTION {name}({args})'
                ' RETURNS {returns}'
                ' AS $${body}$$'
                ' LANGUAGE {lang}',
            ).format(
                name=sql.SQL(func['name']),
                args=sql.SQL(func['args']),
                returns=sql.SQL(func['returns']),
                body=sql.SQL(func['body']),
                lang=sql.SQL(func['language']),
            ),
        )
