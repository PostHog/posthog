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

# Context keys some product must register a check for; an export naming one with no check is denied.
_REQUIRED_CONTEXT_KEYS = ("session_recording_id",)


def _deny_all(
    sources: Collection[tuple[int, str]], user_access_control: "UserAccessControl"
) -> Mapping[tuple[int, str], SourceAccess]:
    return dict.fromkeys(sources, SourceAccess.DENIED)


def register(*, context_key: str, resolve: SourceAccessResolver, resource: APIScopeObject, denied_message: str) -> None:
    registration = ExportSourceAccess(
        context_key=context_key, resolve=resolve, resource=resource, denied_message=denied_message
    )
    existing = _export_source_access.get(context_key)
    if existing is not None and existing != registration:
        raise ValueError(f"Source access is already registered for the {context_key} export context.")
    _export_source_access[context_key] = registration


def export_source_accesses() -> tuple[ExportSourceAccess, ...]:
    unchecked = tuple(
        ExportSourceAccess(
            context_key=context_key,
            resolve=_deny_all,
            resource="export",
            denied_message="This export can't be checked right now. Try again later, and contact support if it keeps happening.",
        )
        for context_key in _REQUIRED_CONTEXT_KEYS
        if context_key not in _export_source_access
    )
    return (*_export_source_access.values(), *unchecked)
