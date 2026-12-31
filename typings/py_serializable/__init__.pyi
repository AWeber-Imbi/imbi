"""The py_serializable decorators that cyclonedx uses.

The library types its class decorators as an intersection, which a type
checker cannot read. These stubs say that a decorator keeps the class.

"""

from collections.abc import Callable
from typing import Any, TypeVar, overload

_T = TypeVar('_T')

@overload
def serializable_class(cls: type[_T]) -> type[_T]: ...
@overload
def serializable_class(
    cls: None = None, **options: Any
) -> Callable[[type[_T]], type[_T]]: ...
def serializable_enum(cls: type[_T]) -> type[_T]: ...
def __getattr__(name: str) -> Any: ...
