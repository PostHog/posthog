"""The products that decide who may export a source, by the export context key that names it."""

from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING, Protocol

from posthog.dataclasses import frozen
from posthog.scopes.catalog import APIScopeObject

from products.exports.backend.facade.contracts import SourceAccess

if TYPE_CHECKING:
    from products.access_control.backend.facade.user_access_control import UserAccessControl


class SourceAccessResolver(Protocol):
    def __call__(
        self, sources: Collection[tuple[int, str]], user_access_control: "UserAccessControl"
    ) -> Mapping[tuple[int, str], SourceAccess]: ...


@frozen
class ExportSourceAccess:
    context_key: str
    resolve: SourceAccessResolver
    resource: APIScopeObject
    denied_message: str


_export_source_access: dict[str, ExportSourceAccess] = {}


def register(*, context_key: str, resolve: SourceAccessResolver, resource: APIScopeObject, denied_message: str) -> None:
    registration = ExportSourceAccess(
        context_key=context_key, resolve=resolve, resource=resource, denied_message=denied_message
    )
    existing = _export_source_access.get(context_key)
    if existing is not None and existing != registration:
        raise ValueError(f"Source access is already registered for the {context_key} export context.")
    _export_source_access[context_key] = registration


def export_source_accesses() -> list[ExportSourceAccess]:
    return list(_export_source_access.values())
