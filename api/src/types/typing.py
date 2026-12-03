from __future__ import annotations

from typing import Any, Protocol, Type, TypeVar, Union, runtime_checkable

T = TypeVar("T")


@runtime_checkable
class SupportsIdInt(Protocol):
    id: int


@runtime_checkable
class SupportsIdStr(Protocol):
    id: str


SupportsId = Union[SupportsIdInt, SupportsIdStr]


def build_gql(cls: Type[T], **kwargs: Any) -> T:
    """
    Construct a Strawberry GraphQL type from dynamically built keyword arguments.

    Strawberry types are checked against their dataclass-style constructors, so
    callers that assemble ``kwargs`` at runtime go through this helper to keep
    that deliberate loss of checking in one place.
    """
    return cls(**kwargs)
