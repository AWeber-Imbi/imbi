"""Validation of a parsed ``workflow.toml`` for imbi-api and the editor.

This module needs only the definition models, so it imports no engine
dependency.
"""

from __future__ import annotations

import pathlib
import typing

import pydantic

from imbi.swarm.models import workflow

if typing.TYPE_CHECKING:
    import collections.abc


#: The fields of a ``claude`` action that name a file of the version.
PROMPT_FIELDS = ('task_prompt', 'planning_prompt', 'validation_prompt')


def refused_marketplaces(
    marketplaces: collections.abc.Iterable[str],
    allowed: collections.abc.Iterable[str],
) -> list[str]:
    """An error for each marketplace that is not in ``allowed``."""
    return [
        f'plugins: marketplace {name!r} is not allowed in this organization'
        for name in sorted(set(marketplaces) - set(allowed))
    ]


def validate(
    data: dict[str, typing.Any],
    allowed_marketplaces: collections.abc.Set[str],
    files: collections.abc.Collection[str],
) -> workflow.WorkflowConfiguration | list[str]:
    """Validate a parsed ``workflow.toml``.

    Returns the model, or a list of error messages. The model refuses
    the ``mcp_servers`` section. This function also refuses a plugin
    marketplace that is not in ``allowed_marketplaces`` (ADR 0029, D16),
    and a prompt of a ``claude`` action that is not a path in ``files``,
    the paths of the other files of the version (the engine reads the
    prompt from that file).
    """
    try:
        configuration = workflow.WorkflowConfiguration.model_validate(data)
    except pydantic.ValidationError as error:
        return [
            f'{".".join(str(part) for part in item["loc"]) or "<root>"}: '
            f'{item["msg"]}'
            for item in error.errors()
        ]
    plugins = configuration.plugins
    marketplaces = set(plugins.marketplaces) | {
        spec.rpartition('@')[2]
        for spec in plugins.enabled_plugins
        if '@' in spec
    }
    errors = refused_marketplaces(marketplaces, allowed_marketplaces)
    errors.extend(
        f'actions.{index}.{field}: {value!r} is not a file of the version; '
        'give the path of a file, for example prompts/task.md'
        for index, action in enumerate(configuration.actions)
        if isinstance(action, workflow.WorkflowClaudeAction)
        for field in PROMPT_FIELDS
        if (value := getattr(action, field)) is not None
        # The engine reads ``workflow/<value>``: './a' is 'a'.
        and str(pathlib.PurePosixPath(value)) not in files
    )
    return errors or configuration


def json_schema() -> dict[str, typing.Any]:
    """Return the JSON Schema of ``WorkflowConfiguration``."""
    return workflow.WorkflowConfiguration.model_json_schema()
