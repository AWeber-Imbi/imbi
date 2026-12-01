"""Durable activity log for global maintenance operations.

Valkey stays authoritative for the *live* run -- counters, the pending
set, the lock. This module is the durable history of what the run did,
in the ClickHouse ``maintenance_log`` table, so a failure is still
answerable ("which project, and why?") long after the Valkey keys have
expired.

Three kinds of row, told apart by ``event_type``:

- ``run`` -- :func:`record_run`, once per finished run, carrying the
  final Valkey counters;
- ``attempt`` -- :meth:`ItemLog.attempt`, once per project per claim,
  written by the worker whatever the outcome;
- ``activity`` -- :meth:`ItemLog.record`, whatever the operation itself
  chose to say while working on that attempt, plus the ``imbi.*`` log
  records emitted during it (:class:`CaptureHandler`).

Every write here is **best-effort**: the log is observability, not the
product, and a ClickHouse outage must never fail maintenance work or
wedge a run. Callers get no exception and no return value to check.

``record`` only buffers, so an operation can call it inside a loop
without paying a round trip per row; the worker flushes the buffer once
per item. Rows go out on the ``maintenance_log`` stream, where the
ClickHouse sink batches them, because a full sweep is tens of thousands
of flushes, and one MergeTree part per flush is how a table earns a
"too many parts" complaint.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import dataclasses
import logging
import typing
from collections import abc

import orjson
import pydantic

from imbi.common import iggy, models, redact

LOGGER = logging.getLogger(__name__)

TABLE = 'maintenance_log'

MAX_MESSAGE_LEN = 2_000
MAX_DETAIL_BYTES = 8_192

#: Cap on the activity rows one work item may buffer. An operation that
#: records per release meets projects with thousands of them, and a
#: reconcile report's first run is exactly when every release
#: disagrees -- so this is the expected shape of a migration, not a
#: pathological one. The buffer becomes a single insert, so it is the
#: one dimension of a row set still unbounded after ``message`` and
#: ``detail`` are capped. The terminal ``attempt`` row is never
#: dropped: it is what the counts and the UI page on.
MAX_ITEM_ROWS = 1_000

#: Cap on one insert. clickhouse-connect's own socket timeout defaults
#: to 300s, and a worker flushes once per work item -- a stalled server
#: would otherwise cost a sweep five minutes per project. Timing out
#: costs the run its log rows, which is the trade this module always
#: makes.
WRITE_TIMEOUT_SECONDS = 10.0

#: Outcome of one attempt or activity. ``deferred`` is a rate-limit
#: requeue -- claimed, paused, handed back -- which is neither a failure
#: nor work done.
Disposition = typing.Literal['succeeded', 'skipped', 'failed', 'deferred']

#: The disposition of an activity row copied from a log record: the
#: record's level name.
LogLevel = typing.Literal['debug', 'info', 'warning', 'error', 'critical']

#: Outcome of a whole run. ``abandoned`` is derived in Valkey from a
#: lapsed lock and is never written here: an abandoned run is one that
#: never reached a terminal row.
RunDisposition = typing.Literal['completed', 'cancelled']


def _sanitize_detail(detail: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Coerce *detail* to something the JSON column will accept.

    Values that will not serialize become their ``str()``; a payload over
    :data:`MAX_DETAIL_BYTES` is dropped entirely for a ``_truncated``
    marker, rather than failing the write. Callers pass ids, counts, and
    statuses they chose -- never raw remote payloads -- so this is a
    backstop, not a redaction pass.
    """
    if not detail:
        return {}
    coerced: dict[str, typing.Any] = {}
    for key, value in detail.items():
        try:
            orjson.dumps(value)
        except TypeError:
            value = str(value)
        coerced[str(key)] = value
    if len(orjson.dumps(coerced)) > MAX_DETAIL_BYTES:
        return {'_truncated': True}
    return coerced


async def _write(rows: list[models.MaintenanceLogRecord]) -> None:
    """Publish *rows*, swallowing every failure."""
    if not rows:
        return
    try:
        async with asyncio.timeout(WRITE_TIMEOUT_SECONDS):
            # ``publish`` takes ``list[BaseModel]``, which is invariant,
            # so a list of one concrete model type does not satisfy it
            # directly.
            await iggy.publish(
                TABLE,
                'maintenance',
                typing.cast('list[pydantic.BaseModel]', rows),
            )
    except Exception:
        LOGGER.exception(
            'maintenance log write dropped %d row(s) for run %s',
            len(rows),
            rows[0].run_id,
        )


async def record_run(
    slug: str,
    run_id: str,
    disposition: RunDisposition,
    started_by: str = '',
    **detail: typing.Any,
) -> None:
    """Write the terminal row for a whole run.

    ``detail`` carries the run's final Valkey counters, which are the
    authoritative ones. A run row claiming three failures beside two
    ``failed`` attempt rows is how a gap in this best-effort log becomes
    visible instead of silent.
    """
    try:
        row = models.MaintenanceLogRecord(
            run_id=run_id,
            slug=slug,
            event_type='run',
            disposition=disposition,
            started_by=started_by,
            detail=_sanitize_detail(detail),
        )
    except Exception:
        # Best-effort covers building the row, not just writing it:
        # ``record_run`` is called from run finalization and from
        # cancellation, neither of which may fail over a log row.
        LOGGER.exception(
            'maintenance log dropped the run row for %s run %s', slug, run_id
        )
        return
    await _write([row])


class ItemLog:
    """Buffers one claimed item's rows; the worker flushes them.

    An operation holds this through :class:`MaintenanceContext` and calls
    :meth:`record`; the worker owns :meth:`attempt` and :meth:`flush`.
    """

    def __init__(
        self,
        slug: str,
        run_id: str,
        attempt_id: str,
        item_id: str,
        project_id: str = '',
        project_slug: str = '',
        started_by: str = '',
        *,
        organization_id: str,
    ) -> None:
        self.slug = slug
        self.run_id = run_id
        self.attempt_id = attempt_id
        self.item_id = item_id
        self.project_id = project_id
        self.project_slug = project_slug
        self.started_by = started_by
        self.organization_id = organization_id
        self._rows: list[models.MaintenanceLogRecord] = []
        self._dropped = 0

    def record(
        self,
        disposition: Disposition | LogLevel,
        action: str,
        message: str = '',
        **detail: typing.Any,
    ) -> None:
        """Buffer one activity row. Synchronous -- does no I/O.

        Past :data:`MAX_ITEM_ROWS` the row is counted and dropped. A
        caller in a loop over ten thousand releases gets the first
        thousand and a marker saying what it is missing, rather than an
        insert nobody can hold.
        """
        if len(self._rows) >= MAX_ITEM_ROWS:
            self._dropped += 1
            return
        row = self._row('activity', disposition, action, message, detail)
        if row is not None:
            self._rows.append(row)

    def capture(self, record: logging.LogRecord) -> None:
        """Buffer one log record as an activity row.

        The level is the disposition and the logger name is the action,
        so the rows read like the server log. More people can read this
        table than the server log, so the message is scrubbed of
        credential-shaped text, and an exception shows only as its type,
        whether it is attached or passed as a format argument: its text
        can hold a URL or a response body, which is why the worker
        records "See server logs" for an unexpected failure. Shares the
        :data:`MAX_ITEM_ROWS` cap with :meth:`record`.
        """
        args = record.args
        if isinstance(args, tuple):
            args = tuple(_hide_exception(arg) for arg in args)
        elif args:
            args = {key: _hide_exception(v) for key, v in args.items()}
        message = str(record.msg)
        if args:
            message %= args
        message = redact.scrub(message)
        if record.exc_info and record.exc_info[1] is not None:
            message = f'{message} ({type(record.exc_info[1]).__name__})'
        level = typing.cast('LogLevel', record.levelname.lower())
        self.record(level, record.name, message)

    def attempt(
        self,
        disposition: Disposition,
        message: str = '',
        duration_ms: int = 0,
        **detail: typing.Any,
    ) -> None:
        """Buffer this item's terminal row (worker-owned).

        Exempt from :data:`MAX_ITEM_ROWS`: dropping the row the counts
        and the UI page on would hide the whole attempt.
        """
        row = self._row('attempt', disposition, '', message, detail)
        if row is not None:
            row.duration_ms = duration_ms
            if self._dropped:
                row.detail['_dropped_activity_rows'] = self._dropped
            self._rows.append(row)

    async def flush(self) -> None:
        """Write and clear the buffer. Best-effort; never raises."""
        if not self._rows:
            return
        rows, self._rows = self._rows, []
        self._dropped = 0
        await _write(rows)

    @property
    def buffered(self) -> int:
        """How many rows are waiting on a flush (tests, diagnostics)."""
        return len(self._rows)

    @property
    def rows(self) -> tuple[models.MaintenanceLogRecord, ...]:
        """The buffered rows, for tests and diagnostics.

        A copy: the buffer is the writer's, and a caller that mutated it
        would silently change what gets written.
        """
        return tuple(self._rows)

    def _row(
        self,
        event_type: typing.Literal['attempt', 'activity'],
        disposition: str,
        action: str,
        message: str,
        detail: dict[str, typing.Any],
    ) -> models.MaintenanceLogRecord | None:
        """Build one row, or ``None`` when building it fails.

        ``record`` is called synchronously from inside an operation, so
        a value that survives :func:`_sanitize_detail` but not model
        validation would otherwise fail the operation's own work over a
        log row.
        """
        try:
            return models.MaintenanceLogRecord(
                run_id=self.run_id,
                attempt_id=self.attempt_id,
                item_id=self.item_id,
                slug=self.slug,
                event_type=event_type,
                disposition=disposition,
                action=action,
                project_id=self.project_id,
                project_slug=self.project_slug,
                message=message[:MAX_MESSAGE_LEN],
                detail=_sanitize_detail(detail),
                started_by=self.started_by,
                organization_id=self.organization_id,
            )
        except Exception:
            LOGGER.exception(
                'maintenance log dropped a %s row for %s item %s',
                event_type,
                self.slug,
                self.item_id,
            )
            return None


@dataclasses.dataclass(slots=True)
class MaintenanceContext:
    """Execution metadata for one claimed item.

    Passed keyword-only into every ``execute_*`` so the dependency is
    visible in the signature and assertable in tests. Only log capture
    uses an ambient context variable (:func:`capturing`), because a log
    call has no ``ctx`` to pass.
    """

    run_id: str
    attempt_id: str
    #: The work item this run enumerated. Every operation but
    #: ``search-reindex`` enumerates projects, so for all of those it is
    #: also :attr:`project_id`.
    item_id: str
    project_id: str
    project_slug: str
    log: ItemLog
    #: The id of the organization that owns :attr:`project_id`;
    #: ``''`` when there is no project.
    organization_id: str = ''


def _hide_exception(value: object) -> object:
    """Replace an exception with its type name; keep any other value."""
    if isinstance(value, BaseException):
        return f'<{type(value).__name__}>'
    return value


#: The attempt whose activity log receives captured log records. Set only
#: while an operation executes, so a record from any other task on this
#: instance goes nowhere. Tasks that the operation creates copy it.
_CURRENT: contextvars.ContextVar[ItemLog | None] = contextvars.ContextVar(
    'maintenance_item_log', default=None
)


class CaptureHandler(logging.Handler):
    """Copy log records emitted during an attempt into its activity log.

    Records from this module are ignored: building or writing a row can
    log a failure, and capturing that would recurse.
    """

    def emit(self, record: logging.LogRecord) -> None:
        item = _CURRENT.get()
        if item is None or record.name == __name__:
            return
        try:
            item.capture(record)
        except Exception:  # noqa: BLE001
            self.handleError(record)


def install_capture() -> None:
    """Attach :class:`CaptureHandler` to the ``imbi`` logger once.

    Called by the worker rather than at import, because the logging
    configuration closes every handler that exists when it runs.
    """
    logger = logging.getLogger('imbi')
    if not any(isinstance(h, CaptureHandler) for h in logger.handlers):
        logger.addHandler(CaptureHandler(logging.INFO))


@contextlib.contextmanager
def capturing(item: ItemLog) -> abc.Generator[None]:
    """Send log records emitted in this block to *item*."""
    token = _CURRENT.set(item)
    try:
        yield
    finally:
        _CURRENT.reset(token)
