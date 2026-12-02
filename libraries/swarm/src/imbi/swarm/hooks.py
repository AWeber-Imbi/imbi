"""The reporter, cancel check, and message callbacks of a project run.

``entrypoints.run_project`` sets a ``Session`` for its task. A context
variable carries it to each place that reports or checks, also the
clients and the tool handlers of a Claude session, with no change to
each signature between.
"""

import collections.abc
import contextvars
import dataclasses
import typing

from imbi.swarm import errors, models

Reporter = collections.abc.Callable[
    [models.ProjectEvent], collections.abc.Awaitable[None]
]
CancelCheck = collections.abc.Callable[[], collections.abc.Awaitable[bool]]
#: Gets each message of the Claude sessions of a project run.
MessageHook = collections.abc.Callable[[typing.Any], None]


@dataclasses.dataclass
class Session:
    """The callbacks of one project run, and its count of writes."""

    reporter: Reporter | None = None
    cancel_check: CancelCheck | None = None
    on_message: MessageHook | None = None
    writes: int = 0


session: contextvars.ContextVar[Session | None] = contextvars.ContextVar(
    'session', default=None
)


async def emit(
    kind: models.ProjectEventKind,
    action: str | None = None,
    stage: str | None = None,
    **data: typing.Any,
) -> None:
    """Send one event to the reporter, if there is one."""
    current = session.get()
    if current is None:
        return
    if kind == models.ProjectEventKind.external_write:
        current.writes += 1
    if current.reporter is not None:
        await current.reporter(
            models.ProjectEvent(
                kind=kind, action=action, stage=stage, data=data
            )
        )


def write_count() -> int:
    """Return the number of external writes of the session so far."""
    current = session.get()
    return current.writes if current else 0


async def check_cancel(before: str) -> None:
    """Raise ``Cancelled`` when the cancel check asks to stop.

    ``before`` names the step that would come next, for the message.
    """
    current = session.get()
    if current and current.cancel_check and await current.cancel_check():
        raise errors.Cancelled(f'cancelled before {before}')
