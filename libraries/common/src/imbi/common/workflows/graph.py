"""The graph and settings of a workflow version (ADR 0021)."""

import re
import typing

import pydantic

#: The pattern of a node key. A reference names a node by its key.
KEY_PATTERN = r'^[a-z][a-z0-9_]*$'

#: One plain reference to a run-time value, such as ``{{ calc.result.x }}``.
REFERENCE = r'\{\{\s*[a-z][a-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+\s*\}\}'

WHOLE_REFERENCE = re.compile(
    r'^\{\{\s*([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_]+)*)\s*\}\}$'
)


class Position(pydantic.BaseModel):
    x: float
    y: float


class Node(pydantic.BaseModel):
    id: str = pydantic.Field(min_length=1)
    key: str = pydantic.Field(pattern=KEY_PATTERN)
    type: str = pydantic.Field(min_length=1)
    title: str
    position: Position
    params: dict[str, typing.Any] = {}
    join: typing.Literal['any', 'all'] = 'any'
    #: Override the step type's timeout and retries.
    timeout_seconds: int | None = pydantic.Field(default=None, gt=0)
    retries: int | None = pydantic.Field(default=None, ge=0, le=10)


class Edge(pydantic.BaseModel):
    """An edge from output ``port`` of ``source`` to ``target``."""

    source: str
    port: int = pydantic.Field(ge=0)
    target: str


class Graph(pydantic.BaseModel):
    nodes: list[Node] = []
    edges: list[Edge] = []


class Settings(pydantic.BaseModel):
    concurrency_mode: typing.Literal[
        'unlimited', 'one_at_a_time', 'one_per_key'
    ] = 'unlimited'
    #: A key template (:func:`imbi.common.workflows.validation.key_paths`),
    #: such as ``{{ trigger.service }}``. Used only with ``one_per_key``.
    concurrency_key: str | None = None
    #: A key template, such as
    #: ``{{ trigger.payload.repository.full_name }}:{{ trigger.payload.
    #: workflow_run.head_sha }}``. A run whose key matches a run of the
    #: workflow made within ``dedupe_window_seconds`` is skipped
    #: (ADR 0021, Dedupe).
    dedupe_key: str | None = None
    #: How long a run's dedupe key skips a repeat. ``None``: no limit.
    dedupe_window_seconds: int | None = pydantic.Field(default=None, gt=0)
    max_run_time_seconds: int = pydantic.Field(default=7200, gt=0)
    on_failure: typing.Literal['notify_owner_team', 'none'] = (
        'notify_owner_team'
    )
    #: Comment on the ticket that started a run when the run fails or
    #: times out (ADR 0021, Amendment: tell the origin ticket). Off by
    #: default: a workflow that every ticket of the org starts would
    #: comment on tickets whose people do not know it.
    notify_ticket_on_failure: bool = False


class ValidationIssue(pydantic.BaseModel):
    severity: typing.Literal['error', 'warning']
    code: str
    message: str
    node_id: str | None = None
    edge_index: int | None = None


class ValidationResult(pydantic.BaseModel):
    issues: list[ValidationIssue] = []
