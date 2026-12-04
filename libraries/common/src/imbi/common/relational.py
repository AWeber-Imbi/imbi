"""Create a plain Postgres schema from a declarative TOML definition.

Follows :mod:`imbi.common.graph.initializer`: read a declarative TOML file,
compose identifiers with :mod:`psycopg.sql`, and issue only ``IF NOT EXISTS``
DDL so a re-run is a no-op. There is no migration framework in this repo, so
column changes are additive and applied here.

The TOML holds a ``tables`` list. Each table has ``name``, a ``columns``
map of name to SQL type, a ``primary_key`` with ``columns``, optional
``constraints`` (table constraints as SQL, for example a foreign key on two
columns), and optional ``indexes`` with ``name``, ``columns``, ``unique``, and
``nulls_not_distinct``.

An existing table gets new columns and new indexes, so a unique key that a
later table refers to is a unique index. A new constraint applies only to a
table that does not exist yet: ``CREATE TABLE IF NOT EXISTS`` ignores it on
an existing table.

A change that is not additive (a rename, a new constraint on an existing
table) is a ``steps`` entry: ``name``, ``when`` (a query that returns one
boolean), and ``sql``. Steps run in order, before the tables, each in its
own transaction. A step runs only when ``when`` returns true, so ``when``
must return false once the step is done. There is no table of completed
steps. A step with ``after_tables = true`` runs after the tables instead,
for a change to a table that the initializer may create in the same run
(a trigger on it, for example). A step with ``transaction = false`` runs
on the autocommit connection, without a transaction, for a statement that
cannot run in one (``CREATE INDEX CONCURRENTLY``, for example). Its ``sql``
can be a list of statements, and each one runs separately. If a statement
fails, the statements before it stay done, so ``when`` must also be true
for that partial state.

A declared table that is a view is skipped. After a step moves a table and
leaves a view under the old name, an older release still declares the old
name, and Postgres cannot index a view.
"""

import logging
import pathlib
import tomllib
import typing
from collections import abc

import psycopg
import psycopg_pool
from psycopg import sql

from imbi.common import settings

LOGGER = logging.getLogger(__name__)


def create_pool(
    configure: abc.Callable[
        [psycopg.AsyncConnection[typing.Any]], abc.Awaitable[None]
    ]
    | None = None,
) -> psycopg_pool.AsyncConnectionPool[psycopg.AsyncConnection[typing.Any]]:
    """Return an unopened connection pool for the ``url`` in the settings.

    The connections do not use server-side prepared statements
    (``prepare_threshold=None``). A deploy changes tables while the pods
    of the earlier release are still connected. A statement that such a
    connection prepared before the change then fails with ``cached plan
    must not change result type``. A transaction pooler (PgBouncer) can
    also give each transaction a different server session, where a
    prepared statement does not exist.
    """
    postgres = settings.Postgres()
    return psycopg_pool.AsyncConnectionPool(
        conninfo=str(postgres.url),
        min_size=postgres.min_pool_size,
        max_size=postgres.max_pool_size,
        kwargs={'prepare_threshold': None},
        check=psycopg_pool.AsyncConnectionPool.check_connection,
        configure=configure,
        open=False,
    )


def load_schemata(path: pathlib.Path) -> dict[str, typing.Any]:
    """Return the parsed schema definition in ``path``."""
    return tomllib.loads(path.read_text())


async def initialize(
    schema: str, schemata: dict[str, typing.Any], lock_key: str
) -> None:
    """Create the schema, tables, and indexes.

    Serialized across replicas by a session-level advisory lock on
    ``lock_key``, because every replica runs this on every start and `IF
    NOT EXISTS` is not race-free in PostgreSQL: two backends that both find
    an object absent can both proceed to create it, and the loser raises
    `duplicate key value violates unique constraint
    "pg_type_typname_nsp_index"` rather than quietly doing nothing.

    A lock rather than catching that error. Catching it would make the race
    invisible while leaving whichever replica lost part-way through its
    table-and-index sequence, so a replica could start against a schema it
    only half created. Holding the lock makes bootstrap what it always should
    have been -- one replica at a time, each seeing the finished work of the
    last.
    """
    postgres = settings.Postgres()
    async with (
        await psycopg.AsyncConnection.connect(
            postgres.session_url, autocommit=True
        ) as conn,
        conn.cursor() as cursor,
    ):
        await cursor.execute(
            'SELECT pg_advisory_lock(hashtextextended(%s::text, 0))',
            (lock_key,),
        )
        try:
            await _create_schema(cursor, schema)
            steps = schemata.get('steps', [])
            for step in steps:
                if not step.get('after_tables'):
                    await _run_step(conn, step)
            views = await _views(cursor, schema)
            for table in schemata.get('tables', []):
                if table['name'] in views:
                    continue
                await _create_table(cursor, schema, table)
                await _create_indexes(cursor, schema, table)
            for step in steps:
                if step.get('after_tables'):
                    await _run_step(conn, step)
        finally:
            await cursor.execute(
                'SELECT pg_advisory_unlock(hashtextextended(%s::text, 0))',
                (lock_key,),
            )


class OrganizationDeleted(Exception):
    """The organization was deleted before the write took its lock."""


async def initialize_deleted_organizations() -> None:
    """Create the table of deleted organization ids.

    Each module whose writers call :func:`lock_organization_shared` calls
    this from its ``initialize``.
    """
    await initialize(
        'organizations',
        load_schemata(
            pathlib.Path(__file__).parent / 'organizations_schemata.toml'
        ),
        'imbi.common.initialize.organizations',
    )


async def mark_organization_deleted(
    conn: psycopg.AsyncConnection[typing.Any], organization_id: str
) -> None:
    """Record the delete, in the transaction that deletes the rows.

    Call it while the delete lock is held exclusively.
    """
    await conn.execute(
        'INSERT INTO organizations.deleted (organization_id) VALUES (%s)'
        ' ON CONFLICT DO NOTHING',
        (organization_id,),
    )


def organization_delete_lock_key(organization_id: str) -> str:
    """The advisory lock key that an organization delete holds.

    The delete holds it exclusively (``Graph.locked_with_connection``).
    """
    return f'organization-delete:{organization_id}'


async def lock_organization_shared(
    conn: psycopg.AsyncConnection[typing.Any], organization_id: str
) -> None:
    """Take the shared lock on the organization for this transaction.

    A writer of rows that an organization delete counts or removes calls
    this in its transaction before it writes. The writer waits while a
    delete of the organization runs, and a delete waits for the writer
    to commit, so a delete cannot miss the row. Writers do not wait for
    each other.

    Raises:
        OrganizationDeleted: A delete of the organization committed
            before this writer got the lock.

    """
    await conn.execute(
        'SELECT pg_advisory_xact_lock_shared(hashtextextended(%s, 0))',
        (organization_delete_lock_key(organization_id),),
    )
    cursor = await conn.execute(
        'SELECT 1 FROM organizations.deleted WHERE organization_id = %s',
        (organization_id,),
    )
    if await cursor.fetchone():
        raise OrganizationDeleted(
            f'Organization {organization_id} was deleted'
        )


async def _create_schema(
    cursor: psycopg.AsyncCursor[typing.Any], schema: str
) -> None:
    await cursor.execute(
        sql.SQL('CREATE SCHEMA IF NOT EXISTS {schema}').format(
            schema=sql.Identifier(schema)
        )
    )


async def _run_step(
    conn: psycopg.AsyncConnection[typing.Any], step: dict[str, typing.Any]
) -> None:
    if step.get('transaction', True):
        async with conn.transaction():
            await _run_step_sql(conn, step)
    else:
        await _run_step_sql(conn, step)


async def _run_step_sql(
    conn: psycopg.AsyncConnection[typing.Any], step: dict[str, typing.Any]
) -> None:
    cursor = await conn.execute(step['when'])
    row = await cursor.fetchone()
    if row and row[0]:
        LOGGER.info('Running schema step %s', step['name'])
        statements: list[typing.Any] = step['sql']
        if isinstance(statements, str):
            statements = [statements]
        for statement in statements:
            await conn.execute(statement)


async def _views(
    cursor: psycopg.AsyncCursor[typing.Any], schema: str
) -> set[str]:
    await cursor.execute(
        'SELECT c.relname FROM pg_class c'
        ' JOIN pg_namespace n ON n.oid = c.relnamespace'
        " WHERE n.nspname = %s AND c.relkind = 'v'",
        (schema,),
    )
    return {row[0] for row in await cursor.fetchall()}


async def _create_table(
    cursor: psycopg.AsyncCursor[typing.Any],
    schema: str,
    table: dict[str, typing.Any],
) -> None:
    col_defs = sql.SQL(', ').join(
        sql.SQL('{name} {type}').format(
            name=sql.Identifier(name), type=sql.SQL(col_type)
        )
        for name, col_type in table['columns'].items()
    )
    pk_def = sql.SQL('PRIMARY KEY ({cols})').format(
        cols=sql.SQL(', ').join(
            sql.Identifier(col) for col in table['primary_key']['columns']
        )
    )
    constraints = sql.SQL('').join(
        sql.SQL(', ') + sql.SQL(constraint)
        for constraint in table.get('constraints', [])
    )
    await cursor.execute(
        sql.SQL(
            'CREATE TABLE IF NOT EXISTS {table}'
            ' ({col_defs}, {pk_def}{constraints})'
        ).format(
            table=sql.Identifier(schema, table['name']),
            col_defs=col_defs,
            pk_def=pk_def,
            constraints=constraints,
        )
    )
    await _add_missing_columns(cursor, schema, table)


async def _add_missing_columns(
    cursor: psycopg.AsyncCursor[typing.Any],
    schema: str,
    table: dict[str, typing.Any],
) -> None:
    """Add columns declared since the table was created.

    ``CREATE TABLE IF NOT EXISTS`` silently ignores new columns on an
    existing table, which would leave a deployed schema behind this file.

    The catalog is read first so the steady state issues no DDL at all: even
    a no-op ``ALTER TABLE`` takes a brief ACCESS EXCLUSIVE lock, and every
    replica runs this on every start, where other replicas' queries would
    queue behind it.
    """
    await cursor.execute(
        'SELECT column_name FROM information_schema.columns'
        ' WHERE table_schema = %s AND table_name = %s',
        (schema, table['name']),
    )
    existing = {row[0] for row in await cursor.fetchall()}
    for name, col_type in table['columns'].items():
        if name in existing:
            continue
        await cursor.execute(
            sql.SQL(
                'ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {name} {type}'
            ).format(
                table=sql.Identifier(schema, table['name']),
                name=sql.Identifier(name),
                type=sql.SQL(col_type),
            )
        )


async def _create_indexes(
    cursor: psycopg.AsyncCursor[typing.Any],
    schema: str,
    table: dict[str, typing.Any],
) -> None:
    for index in table.get('indexes', []):
        unique = sql.SQL('UNIQUE ') if index.get('unique') else sql.SQL('')
        nulls = (
            sql.SQL(' NULLS NOT DISTINCT')
            if index.get('nulls_not_distinct')
            else sql.SQL('')
        )
        await cursor.execute(
            sql.SQL(
                'CREATE {unique}INDEX IF NOT EXISTS {name} ON {table}'
                ' ({cols}){nulls}'
            ).format(
                unique=unique,
                nulls=nulls,
                name=sql.Identifier(index['name']),
                table=sql.Identifier(schema, table['name']),
                cols=sql.SQL(', ').join(
                    sql.Identifier(col) for col in index['columns']
                ),
            )
        )
