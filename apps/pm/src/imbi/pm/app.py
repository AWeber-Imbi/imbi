"""imbi-pm: the PM agent loop with a ``/status`` endpoint."""

import asyncio
import contextlib
import datetime
import typing
from collections import abc

import fastapi
import httpx
import pydantic
import typer

import imbi.pm
from imbi.common import lifespan, sentry, server
from imbi.pm import planner, settings


@contextlib.asynccontextmanager
async def planner_lifespan() -> abc.AsyncGenerator[planner.Planner]:
    """Run the work loop for the life of the process."""
    config = settings.PM()
    stop = asyncio.Event()
    # The model call is slow. Each organization holds one claim request
    # open, so do not limit the connections.
    async with httpx.AsyncClient(
        timeout=180, limits=httpx.Limits(max_connections=None)
    ) as client:
        work = planner.Planner(planner.Api(client, config), config)
        loop = asyncio.create_task(work.run_forever(stop))
        try:
            yield work
        finally:
            stop.set()
            # A model call in flight is cut off. Its claim opens again.
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)


class Status(pydantic.BaseModel):
    service: str = 'imbi-pm'
    status: typing.Literal['ok', 'failing']
    version: str
    started_at: datetime.datetime


def create_app() -> fastapi.FastAPI:
    app = fastapi.FastAPI(
        version=imbi.pm.version,
        started_at=datetime.datetime.now(datetime.UTC),
        lifespan=lifespan.Lifespan(sentry.sentry_lifespan, planner_lifespan),
    )

    @app.get('/status', operation_id='getStatus')
    def status(  # pyright: ignore[reportUnusedFunction]
        request: fastapi.Request, response: fastapi.Response
    ) -> Status:
        """Report that this process is up. It checks no dependency."""
        ok = not lifespan.failed(request)
        if not ok:
            response.status_code = 503
        return Status(
            status='ok' if ok else 'failing',
            version=request.app.version,
            started_at=request.app.extra['started_at'],
        )

    return app


cli = typer.Typer(no_args_is_help=True)
cli.command('serve')(
    server.bind_entrypoint('imbi.pm.app:create_app', default_port=8007)
)


@cli.callback()
def _callback() -> None:  # pyright: ignore[reportUnusedFunction]
    """Imbi PM CLI"""
