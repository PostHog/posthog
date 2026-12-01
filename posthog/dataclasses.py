from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar, dataclass_transform, overload

from pydantic import Field
from pydantic.fields import FieldInfo

_T = TypeVar("_T")


def described(description: str, /) -> FieldInfo:
    """Annotation metadata that documents a field for the API: `name: Annotated[str, described("...")]`.

    The text sits in the annotation and not in the default slot, so a field without a default stays
    a required constructor argument for a type checker, whatever decorator builds the dataclass.
    It is pydantic's `Field(description=...)`, so pydantic models and dataclasses publish it too.
    """
    return Field(description=description)


@overload
def frozen(cls: type[_T], /) -> type[_T]: ...


@overload
def frozen(
    *,
    frozen: bool = True,
    kw_only: bool = True,
    slots: bool = True,
    eq: bool = True,
    order: bool = False,
    repr: bool = True,
    unsafe_hash: bool = False,
    match_args: bool = True,
    weakref_slot: bool = False,
) -> Callable[[type[_T]], type[_T]]: ...


@dataclass_transform(frozen_default=True, kw_only_default=True)
def frozen(cls: Any = None, /, **kwargs: Any) -> Any:
    """House-default dataclass: frozen, keyword-only construction, slotted.

    Use instead of a bare @dataclass for internal value/result objects. Any dataclass
    flag can be overridden per class, e.g. @frozen(slots=False) when the class needs
    functools.cached_property, or @frozen(frozen=False) for a mutable builder.
    """
    return dataclass(cls, **{"frozen": True, "kw_only": True, "slots": True, **kwargs})
