"""The declaration of a workflow step type (ADR 0021)."""

import builtins
import dataclasses
import typing
from collections import abc

import pydantic

from imbi.common.plugins import base

Category = typing.Literal['trigger', 'logic', 'action']


def _no_permissions(_params: dict[str, typing.Any]) -> set[str]:
    return set()


@dataclasses.dataclass(frozen=True)
class StepType:
    """One step type. Each module in :mod:`.registry` declares one."""

    type: str
    category: Category
    label: str
    description: str
    params: builtins.type[pydantic.BaseModel]
    output: builtins.type[pydantic.BaseModel]
    sample_output: dict[str, typing.Any]
    #: Output port names. A type with one output has ``('',)``.
    #: ``None`` means one port per entry of ``params.branches``.
    ports: tuple[str, ...] | None = ('',)
    #: The output port names of a node from its params, valid or not.
    #: Used before ``ports`` when set.
    port_names: abc.Callable[[dict[str, typing.Any]], list[str]] | None = None
    trigger: bool = False
    side_effect: bool = False
    idempotent: bool = True
    #: Seconds a step may run before it fails with ``timeout``. ``None``
    #: means no limit. A node can set its own.
    timeout_seconds: int | None = 300
    #: Retries after an error. A node can set its own.
    retries: int = 0
    required_permissions: abc.Callable[[dict[str, typing.Any]], set[str]] = (
        _no_permissions
    )
    #: Top-level parameters that are never rendered as templates or
    #: checked for references, such as the code of a script.
    raw_params: frozenset[str] = frozenset()
    #: Top-level parameters that are Slack Markdown: each value that a
    #: template prints in them is escaped, so it cannot add a link.
    markdown_params: frozenset[str] = frozenset()
    #: ``params.output_fields`` declares the fields of ``output.result``.
    structured_output: bool = False
    #: The slug of the plugin that gives this type, else ``None``.
    #: imbi-api runs the steps of a plugin type (ADR 0032).
    plugin: str | None = None
    #: The icon of the plugin, in the ``library-icon-name`` form.
    icon: str | None = None
    #: Seconds between the polls of a plugin step that polls.
    poll_seconds: int | None = None
    #: The declaration of a plugin step, for imbi-api to run it.
    descriptor: base.WorkflowStepDescriptor | None = None

    def ports_for(self, params: dict[str, typing.Any]) -> list[str]:
        """Return the output ports of a node of this type.

        A type with ports from ``params.branches`` and no branches has
        one unnamed port.
        """
        if self.port_names is not None:
            return self.port_names(params)
        if self.ports is not None:
            return list(self.ports)
        raw: typing.Any = params.get('branches')
        branches: list[typing.Any] = raw if isinstance(raw, list) else []
        return [str(b) for b in branches] or ['']

    def renderable(
        self, params: dict[str, typing.Any]
    ) -> dict[str, typing.Any]:
        """Return ``params`` without the raw parameters."""
        return {k: v for k, v in params.items() if k not in self.raw_params}

    def describe(self) -> dict[str, typing.Any]:
        """Return the step type as the API serves it."""
        return {
            'type': self.type,
            'category': self.category,
            'label': self.label,
            'description': self.description,
            'trigger': self.trigger,
            'ports': None if self.ports is None else list(self.ports),
            'params_schema': self.params.model_json_schema(),
            'output_schema': self.output.model_json_schema(),
            'sample_output': self.sample_output,
            'side_effect': self.side_effect,
            'idempotent': self.idempotent,
            'timeout_seconds': self.timeout_seconds,
            'retries': self.retries,
            'raw_params': sorted(self.raw_params),
            'plugin': self.plugin,
            'icon': self.icon,
        }
