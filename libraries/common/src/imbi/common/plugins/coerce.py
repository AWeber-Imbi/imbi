"""Read the untyped JSON that a provider API answers."""

import json
import typing


def as_dict(value: object) -> dict[str, typing.Any]:
    """``value`` when it is an object, else an empty one."""
    return (
        typing.cast('dict[str, typing.Any]', value)
        if isinstance(value, dict)
        else {}
    )


def as_list(value: object) -> list[typing.Any]:
    """``value`` when it is an array, else an empty one."""
    return (
        typing.cast('list[object]', value) if isinstance(value, list) else []
    )


def as_text(value: object) -> str:
    """A string as it is; any other value as JSON."""
    return value if isinstance(value, str) else json.dumps(value)
