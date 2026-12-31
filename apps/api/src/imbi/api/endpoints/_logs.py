"""Shared logs plugin calls for the project and org log endpoints.

The helpers take a resolved capability and a plugin context template, so a
caller can use an Integration that it resolved with or without a project.
"""

import asyncio
import collections.abc
import datetime
import logging
import typing

import fastapi

from imbi.api.auth import permissions
from imbi.api.domain import models
from imbi.api.identity import resolution as identity_resolution
from imbi.api.identity.host_integration import attach_identity
from imbi.api.plugins import call_with_timeout
from imbi.api.plugins.resolution import ResolvedCapability
from imbi.common import graph
from imbi.common.plugins.base import (
    LogEntry,
    LogFilter,
    LogHistogramBucket,
    LogQuery,
    LogResult,
    LogsCapability,
    PluginContext,
)
from imbi.common.plugins.errors import CursorExpiredError, PluginQueryInvalid

LOGGER = logging.getLogger(__name__)

_VALID_FILTER_OPS = frozenset({'eq', 'ne', 'contains', 'starts_with', 'regex'})


def parse_time_range(
    start_time: str | None,
    end_time: str | None,
    *,
    ordered: bool = False,
) -> tuple[datetime.datetime, datetime.datetime]:
    """Parse the ISO time range. The default is the last 30 minutes.

    With ``ordered``, a start that is later than the end is a 400. The
    project routes do not set it, so that their behavior stays the same.
    """
    now = datetime.datetime.now(datetime.UTC)
    try:
        start_dt = (
            datetime.datetime.fromisoformat(start_time)
            if start_time
            else now - datetime.timedelta(minutes=30)
        )
        end_dt = datetime.datetime.fromisoformat(end_time) if end_time else now
    except ValueError as exc:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Invalid datetime format: {exc}',
        ) from exc

    # ``fromisoformat`` accepts naive timestamps; coerce them to UTC so
    # plugin handlers always receive aware datetimes (matches the pattern
    # in events.py / operations_log.py).
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=datetime.UTC)
    if end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=datetime.UTC)
    if ordered and start_dt > end_dt:
        raise fastapi.HTTPException(
            status_code=400,
            detail='start_time must not be later than end_time',
        )
    return start_dt, end_dt


def parse_filters(raw: list[str]) -> list[LogFilter]:
    """Parse ``?filter=field:op:value`` query strings."""
    filters: list[LogFilter] = []
    for item in raw:
        parts = item.split(':', 2)
        if len(parts) != 3:
            raise fastapi.HTTPException(
                status_code=400,
                detail=(
                    f'Invalid filter format {item!r}; expected field:op:value'
                ),
            )
        field, op, value = parts
        if op not in _VALID_FILTER_OPS:
            raise fastapi.HTTPException(
                status_code=400,
                detail=(
                    f'Unknown filter op {op!r};'
                    f' allowed: {sorted(_VALID_FILTER_OPS)}'
                ),
            )
        filters.append(
            LogFilter.model_validate(
                {'field': field, 'op': op, 'value': value}
            )
        )
    return filters


def supports_histogram(resolved: ResolvedCapability) -> bool:
    """Return True when the logs capability sets ``supports_histogram``."""
    capability = resolved.entry.manifest.get_capability('logs')
    return bool(capability and capability.hints.get('supports_histogram'))


def _require_credentials(credentials: dict[str, typing.Any]) -> None:
    """Raise 503 when the decrypted credentials are empty."""
    if not credentials:
        raise fastapi.HTTPException(
            status_code=503,
            detail='No credentials configured for this integration',
        )


async def _fan_out[T](
    *,
    db: graph.Graph,
    auth: permissions.AuthContext,
    resolved: ResolvedCapability,
    ctx_template: PluginContext,
    credentials: dict[str, typing.Any],
    environments: list[str],
    call: collections.abc.Callable[
        [LogsCapability, PluginContext], collections.abc.Awaitable[T]
    ],
) -> list[tuple[str | None, T | BaseException]]:
    """Run ``call`` once for each environment.

    Plugin credentials are env-independent, so the caller resolves them
    once. Identity must be hydrated per-env, because env-aware identity
    plugins like AWS IAM IC walk ``Environment → MAPS_TO → AwsAccount``
    to mint env-specific STS keys.

    With zero or one environment, an exception propagates. With two or
    more, the calls run in parallel and an ``Exception`` from one env is
    returned in place of its result, so partial results stay useful.
    """
    # Keep this order: load the identity options, then check the
    # credentials.
    identity_options = (
        await identity_resolution.load_plugin_options(
            db, resolved.identity_integration_id
        )
        if resolved.identity_integration_id
        else None
    )
    _require_credentials(credentials)

    async def one_env(environment: str | None) -> T:
        ctx = ctx_template.model_copy(update={'environment': environment})
        ctx = await attach_identity(
            db, ctx, resolved, auth, identity_options=identity_options
        )
        handler = typing.cast(LogsCapability, resolved.capability_cls())
        return await call_with_timeout(call(handler, ctx))

    envs: list[str | None] = list(environments) if environments else [None]
    if len(envs) == 1:
        return [(envs[0], await one_env(envs[0]))]

    raw_results = await asyncio.gather(
        *(one_env(env) for env in envs), return_exceptions=True
    )
    for result_or_exc in raw_results:
        if isinstance(result_or_exc, PluginQueryInvalid) or (
            isinstance(result_or_exc, BaseException)
            and not isinstance(result_or_exc, Exception)
        ):
            # CancelledError / KeyboardInterrupt / SystemExit must
            # propagate — never downgrade them to a partial failure.
            # A query that the plugin does not accept fails in each env
            # the same way: answer 400, not warnings.
            raise result_or_exc
    return list(zip(envs, raw_results, strict=True))


def _to_response_entries(
    entries: list[LogEntry],
) -> list[models.LogEntryResponse]:
    return [
        models.LogEntryResponse(
            timestamp=e.timestamp,
            message=e.message,
            level=e.level,
            service=e.service,
            raw=e.raw,
        )
        for e in entries
    ]


async def search(
    *,
    db: graph.Graph,
    auth: permissions.AuthContext,
    resolved: ResolvedCapability,
    ctx_template: PluginContext,
    credentials: dict[str, typing.Any],
    query: LogQuery,
    environments: list[str],
) -> models.LogResultResponse:
    """Search logs in one or more environments.

    With two or more environments, the entries of all envs are merged by
    timestamp (desc) and cut to ``query.limit``. Pagination is not
    available, and per-env failures become ``warnings``.
    """
    if query.cursor and len(environments) > 1:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                'Pagination is only supported for single-environment '
                'searches; received multiple environments with a cursor'
            ),
        )

    async def call(handler: LogsCapability, ctx: PluginContext) -> LogResult:
        result = await handler.search(ctx, credentials, query)
        # Stamp the env slug onto each entry's ``raw`` so the UI can
        # render an env column without requiring the upstream log source
        # to include one. Existing values are preserved (handler-supplied
        # env wins).
        if ctx.environment:
            for entry in result.entries:
                if 'environment' not in entry.raw:
                    entry.raw['environment'] = ctx.environment
        return result

    try:
        results = await _fan_out(
            db=db,
            auth=auth,
            resolved=resolved,
            ctx_template=ctx_template,
            credentials=credentials,
            environments=environments,
            call=call,
        )
    except CursorExpiredError as exc:
        raise fastapi.HTTPException(
            status_code=409,
            detail={
                'error': 'cursor_expired',
                'message': str(exc),
            },
        ) from exc

    if len(results) == 1:
        result = typing.cast(LogResult, results[0][1])
        return models.LogResultResponse(
            entries=_to_response_entries(result.entries),
            next_cursor=result.next_cursor,
            total=result.total,
            warnings=result.warnings,
        )

    merged_entries: list[LogEntry] = []
    warnings: list[str] = []
    total: int = 0
    for env, result_or_exc in results:
        if isinstance(result_or_exc, BaseException):
            LOGGER.warning(
                'Log search failed for env=%s: %s', env, result_or_exc
            )
            warnings.append(
                f'Search for environment {env!r} failed: {result_or_exc}'
            )
            continue
        merged_entries.extend(result_or_exc.entries)
        warnings.extend(result_or_exc.warnings)
        if result_or_exc.total is not None:
            total += result_or_exc.total
    merged_entries.sort(key=lambda e: e.timestamp, reverse=True)
    return models.LogResultResponse(
        entries=_to_response_entries(merged_entries[: query.limit]),
        next_cursor=None,
        total=total or None,
        warnings=warnings,
    )


async def histogram(
    *,
    db: graph.Graph,
    auth: permissions.AuthContext,
    resolved: ResolvedCapability,
    ctx_template: PluginContext,
    credentials: dict[str, typing.Any],
    query: LogQuery,
    bucket_count: int,
    environments: list[str],
) -> list[models.LogHistogramBucketResponse]:
    """Return time-bucketed event counts in one or more environments.

    With two or more environments, bucket counts at matching timestamps
    are summed and per-level counts are aggregated. A failure in one env
    is logged and that env's contribution is dropped: the histogram is
    not the place to surface partial-failure warnings (the search
    already does).
    """

    async def call(
        handler: LogsCapability, ctx: PluginContext
    ) -> list[LogHistogramBucket]:
        return await handler.histogram(ctx, credentials, query, bucket_count)

    results = await _fan_out(
        db=db,
        auth=auth,
        resolved=resolved,
        ctx_template=ctx_template,
        credentials=credentials,
        environments=environments,
        call=call,
    )
    if len(results) == 1:
        buckets = typing.cast(list[LogHistogramBucket], results[0][1])
        return [
            models.LogHistogramBucketResponse(
                timestamp=b.timestamp, count=b.count, levels=b.levels
            )
            for b in buckets
        ]

    summed: dict[datetime.datetime, models.LogHistogramBucketResponse] = {}
    for env, result_or_exc in results:
        if isinstance(result_or_exc, BaseException):
            LOGGER.warning(
                'Histogram failed for env=%s: %s', env, result_or_exc
            )
            continue
        for b in result_or_exc:
            slot = summed.get(b.timestamp)
            if slot is None:
                slot = summed[b.timestamp] = models.LogHistogramBucketResponse(
                    timestamp=b.timestamp, count=0, levels={}
                )
            slot.count += b.count
            for lvl, n in (b.levels or {}).items():
                slot.levels[lvl] = slot.levels.get(lvl, 0) + n
    return [summed[ts] for ts in sorted(summed)]


async def schema(
    *,
    db: graph.Graph,
    auth: permissions.AuthContext,
    resolved: ResolvedCapability,
    ctx: PluginContext,
    credentials: dict[str, typing.Any],
) -> list[dict[str, typing.Any]]:
    """Return the log field schema of the logs plugin."""
    ctx = await attach_identity(db, ctx, resolved, auth)
    _require_credentials(credentials)
    handler = typing.cast(LogsCapability, resolved.capability_cls())
    return await call_with_timeout(handler.schema(ctx, credentials))
