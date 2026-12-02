"""Results and events of the engine entry points.

These models have no engine dependencies, so that imbi-api can read
the rows that the planner and the project runs send.
"""

import enum
import typing

import pydantic

from . import imbi  # noqa: TC001 - pydantic needs it at run time


class NotSelectedReason(enum.StrEnum):
    """Why selection did not select a project."""

    filter = 'filter'
    condition = 'condition'
    open_pull_request = 'open_pull_request'
    repository_not_readable = 'repository_not_readable'
    error = 'error'


class NotSelected(pydantic.BaseModel):
    """A candidate that selection did not select."""

    project: imbi.ImbiProject
    reason: NotSelectedReason
    detail: str | None = None


class Selection(pydantic.BaseModel):
    """The result of ``entrypoints.select``."""

    candidates: list[imbi.ImbiProject] = []
    selected: list[imbi.ImbiProject] = []
    not_selected: list[NotSelected] = []


class ProjectRunState(enum.StrEnum):
    """The end state of one project run.

    The runner adds ``interrupted``: only it can see a lost pod.
    """

    succeeded = 'succeeded'
    skipped = 'skipped'
    failed = 'failed'
    cancelled = 'cancelled'
    conflict = 'conflict'


class ProjectRunOutcome(enum.StrEnum):
    """What a ``succeeded`` project run did."""

    pull_request = 'pull_request'
    pushed = 'pushed'
    no_change = 'no_change'
    dry_run = 'dry_run'


class ResumePoint(pydantic.BaseModel):
    """Where a project run starts again, after a failed action.

    A ``primary`` resume starts at the failed action, in the workspace
    of the failed run. A ``followup`` resume runs the followup stage
    again, on the pull request ``pull_request_number``: in the workspace
    of the failed run, or (a followup re-run) in a new clone of the
    pull request branch.
    """

    stage: typing.Literal['primary', 'followup']
    #: The index, in the actions of the definition, of the action that
    #: the resume starts at: the failed action, or the action after it
    #: when the action committed and only the push of its commit failed.
    action_index: int = pydantic.Field(default=0, ge=0)
    #: The name of the failed action.
    action_name: str | None = None
    starting_commit: str | None = None
    has_repository_changes: bool = False
    pull_request_number: int | None = pydantic.Field(default=None, ge=1)
    #: The workspace has a followup commit that the broker did not
    #: accept: a resume pushes it first.
    push_pending: bool = False
    #: The followup cycle that failed made a commit before the failure,
    #: so a resume runs the followup stage again after it.
    cycle_committed: bool = False


class ProjectRunResult(pydantic.BaseModel):
    """The result of ``entrypoints.run_project``.

    A dry run gives ``patch`` and ``diff_stat`` (the committed changes
    since the clone) and makes no external write. A run that failed in
    an action, with ``keep_workspace``, gives ``resume``: the archive
    of its workspace and this point let a later run continue.
    """

    state: ProjectRunState
    outcome: ProjectRunOutcome | None = None
    pull_request_url: str | None = None
    pull_request_number: int | None = None
    pushed_commit: str | None = None
    patch: str | None = None
    diff_stat: str | None = None
    error: str | None = None
    resume: ResumePoint | None = None


class ProjectEventKind(enum.StrEnum):
    """The kinds of event that the reporter callback gets."""

    action_started = 'action_started'
    action_finished = 'action_finished'
    commit = 'commit'
    external_write = 'external_write'
    # The start of a shell or callable action. The runner cannot see the
    # egress of these actions, so it records each as a possible write.
    possible_external_write = 'possible_external_write'
    pull_request = 'pull_request'
    followup_cycle = 'followup_cycle'
    error_handler = 'error_handler'


class ActionResult(enum.StrEnum):
    """The result in an ``action_finished`` event."""

    executed = 'executed'
    skipped = 'skipped'
    failed = 'failed'
    would_write = 'would_write'
    skipped_in_dry_run = 'skipped_in_dry_run'


class ProjectEvent(pydantic.BaseModel):
    """One event of a project run, for the reporter callback.

    ``data`` holds the detail of the kind: ``result`` for
    ``action_finished``, ``commit`` for ``commit``, ``method`` and
    ``url`` for ``external_write``, ``type`` for
    ``possible_external_write``, ``url`` for ``pull_request``,
    ``cycle`` for ``followup_cycle``, ``handler`` and ``behavior`` for
    ``error_handler``.
    """

    kind: ProjectEventKind
    action: str | None = None
    stage: str | None = None
    data: dict[str, typing.Any] = {}
