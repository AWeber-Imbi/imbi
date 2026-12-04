import datetime

import fastapi
import typer

import imbi.scheduler
from imbi.common import (
    access_log,
    graph,
    lifespan,
    metrics,
    posthog,
    relational,
    sentry,
    server,
)
from imbi.scheduler import (
    app_status,
    endpoints,
    lifespans,
    settings,
    store,
    system_tasks,
)


async def _duplicate_slug(
    _request: fastapi.Request, err: Exception
) -> fastapi.responses.JSONResponse:
    return fastapi.responses.JSONResponse(
        status_code=409, content={'detail': str(err)}
    )


async def _organization_deleted(
    _request: fastapi.Request, err: Exception
) -> fastapi.responses.JSONResponse:
    return fastapi.responses.JSONResponse(
        status_code=404, content={'detail': str(err)}
    )


def create_app() -> fastapi.FastAPI:
    """Create and configure the FastAPI application instance."""
    app = fastapi.FastAPI(
        version=imbi.scheduler.version,
        started_at=datetime.datetime.now(datetime.UTC),
        # `graph_lifespan` is here for the endpoints: every route below
        # `/tasks` resolves the caller's permissions from the graph, and
        # `graph.Pool` is what the shared auth dependency injects. It
        # costs the full graph bootstrap (extensions, vlabels, indexes,
        # embeddings table, SQL functions) against schema this member
        # never writes, raced with imbi-api's own bootstrap on every
        # boot -- the same bargain imbi-assistant already makes, and the
        # reason the trigger loop does NOT read the graph.
        # Order matters: `engine_hook` borrows the pool `store_lifespan`
        # opens, and the run history it writes needs ClickHouse.
        lifespan=lifespan.Lifespan(
            sentry.sentry_lifespan,
            lifespans.clickhouse_hook,
            lifespans.iggy_hook,
            graph.graph_lifespan,
            store.store_lifespan,
            system_tasks.hook,
            lifespans.engine_hook,
        ),
    )
    # `/status` stays unprefixed, as imbi-assistant does it: a health check
    # should not move when the API is relocated, and the probes read it
    # directly on the pod rather than through the Caddy mount.
    app.include_router(app_status.router)
    # Unprefixed for the same reason, and the Caddyfile refuses
    # /scheduler/metrics so that the public routes do not reach it.
    metrics.add_route(app)
    # A fresh read rather than `get_settings()`: this runs once at startup, so
    # the parse is free, and the route table should reflect the environment as
    # it is now rather than whenever something first cached it.
    app.include_router(
        endpoints.router, prefix=settings.Scheduler().api_prefix
    )
    # 409: the slug is taken in the organization, or names more than one
    # task the caller can see. The document is valid; the slug conflicts.
    app.add_exception_handler(store.DuplicateSlug, _duplicate_slug)
    # 404: a delete of the organization committed before the write.
    app.add_exception_handler(
        relational.OrganizationDeleted, _organization_deleted
    )
    app.add_middleware(
        access_log.AccessLogMiddleware,
        quiet_paths={'/status', metrics.PATH},
    )
    posthog.install(app)
    return app


cli = typer.Typer(no_args_is_help=True)
cli.command('serve')(server.bind_entrypoint('imbi.scheduler.app:create_app'))


@cli.callback()
def _callback() -> None:  # pyright: ignore[reportUnusedFunction]
    """Imbi Scheduler CLI"""
    # Providing an empty callback forces typer to require a command
    # name - https://typer.tiangolo.com/tutorial/commands/one-or-multiple/
    # This is only necessary since we only have one command.
