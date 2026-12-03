"""
Contract types for authorization.

Frozen dataclasses that define what this product exposes.
No Django imports. Used by facade as inputs/outputs.

Uses ``pydantic.dataclasses.dataclass`` rather than the stdlib
variant — same syntax, same ``is_dataclass()`` compatibility (so
``DataclassSerializer`` keeps working), but with runtime type
validation on construction.
"""

from dataclasses import field, fields
from typing import Self
from uuid import UUID

from pydantic.dataclasses import dataclass

from .enums import Action, Level, ResourceType


@dataclass(frozen=True, kw_only=True)
class OpenFgaStatus:
    """Whether the OpenFGA server answers, and which store and authorization model the client uses."""

    reachable: bool
    api_url: str
    store_name: str | None
    store_id: str | None
    authorization_model_id: str | None
    error: str | None


@dataclass(frozen=True, kw_only=True)
class Parent:
    """The parent a resource falls back to. `type` must match the fallback map; `id=None` means no parent."""

    type: ResourceType
    id: str | None


@dataclass(frozen=True, kw_only=True)
class Resource:
    """One resource, or with `id=None` every resource of `type`, for list and create checks.

    `created_by_id` and `parent` are the facts the current access rules read from the object.
    `created_by_id` is the creator's user id. A resource built without it gives the creator no
    extra access. `parent` is the object it falls back to, such as a warehouse table's source.
    A check on a type that falls back raises without it, because skipping the parent's rules can
    give access the parent denies. Build the resource from the model when the model is at hand.
    """

    type: ResourceType
    id: str | None = None
    project_id: int | None = None
    organization_id: UUID | None = None
    created_by_id: int | None = None
    parent: Parent | None = None

    @classmethod
    def project(cls, project_id: int) -> Self:
        """One project, by the id of its main team."""
        return cls(type=ResourceType.PROJECT, id=str(project_id))

    @classmethod
    def organization(cls, organization_id: UUID | str) -> Self:
        return cls(type=ResourceType.ORGANIZATION, id=str(organization_id))


@dataclass(frozen=True, kw_only=True)
class Subject:
    """The principal a check or a relationship is about. Set exactly one field."""

    user_id: int | None = None
    api_key_id: str | None = None
    share_link_id: int | None = None
    export_token: str | None = field(default=None, repr=False)
    project_secret_key_id: str | None = None
    service: str | None = None
    role_id: UUID | None = None
    members_of: Resource | None = None

    def __post_init__(self) -> None:
        set_count = sum(getattr(self, subject_field.name) is not None for subject_field in fields(self))
        if set_count != 1:
            raise ValueError(f"Set exactly one field of Subject, got {set_count}.")

    @classmethod
    def members(cls, of: Resource) -> Self:
        """Every member of the project or organization that `of` names."""
        return cls(members_of=of)


@dataclass(frozen=True, kw_only=True)
class Context:
    """Request facts that conditional access rules read.

    By default each set field overrides the request's value and each `None` field keeps it.
    With `replace=True` the request context is ignored, and a `None` field means unknown.
    """

    entitlements: frozenset[str] | None = None
    channel: str | None = None
    password_verified: bool | None = None
    replace: bool = False

    @classmethod
    def override(
        cls,
        *,
        entitlements: frozenset[str] | None = None,
        channel: str | None = None,
        password_verified: bool | None = None,
    ) -> Self:
        """A context that replaces the request context instead of merging into it."""
        return cls(entitlements=entitlements, channel=channel, password_verified=password_verified, replace=True)


@dataclass(frozen=True, kw_only=True)
class CheckRequest:
    """One check in a batch. `subject=None` means the current request's subject."""

    resource: Resource
    action: Action
    subject: Subject | None = None


@dataclass(frozen=True, kw_only=True)
class AddRelationshipRequest:
    """Give the subject the relation `level` on the resource."""

    subject: Subject
    resource: Resource
    level: Level


@dataclass(frozen=True, kw_only=True)
class DeleteRelationshipRequest:
    """Remove the relation `level` from the subject, or every relation when `level=None`."""

    subject: Subject
    resource: Resource
    level: Level | None = None


@dataclass(frozen=True, kw_only=True)
class ParentCheck:
    """Rows of a list that the parent's rules can still hide, for a type that falls back to a parent.

    `type` is the parent's type, such as the source of a warehouse table. `parent_ids` names the parents
    whose rules can hide a row, so only a row with one of these parents needs a check. None means that
    every row with a parent needs a check.
    """

    type: ResourceType
    parent_ids: frozenset[str] | None


@dataclass(frozen=True, kw_only=True)
class ObjectIds:
    """The resources of one type a subject may act on, as the short list that differs from the rest.

    `excluded=False`: `ids` are the only resources allowed. `excluded=True`: every resource except `ids`
    is allowed, which is the usual answer when the project grants access by default. So an empty `ids`
    means nothing when `excluded` is False and everything when it is True.
    `ids` follow the organization's access resolution mode, the same mode its list filters use.
    `creator_exempt` means resources the subject created are allowed whatever `ids` say. The caller
    supplies the creator column, because only the enforcement point knows it. `creator_user_id` is the
    subject's user id, set whenever `creator_exempt` is, so a caller that did not name the subject can
    still apply the exemption.
    `complete=False` means the list was capped. `ids` is then empty and `excluded` False, so the caller
    fails closed.
    `parent_check` is set when the parent's rules can hide rows that `ids` allow. A row with a parent that
    `parent_check` names is then allowed only when a `check` of that row, with its parent, also allows it.
    """

    ids: frozenset[str]
    complete: bool
    excluded: bool = False
    creator_exempt: bool = False
    creator_user_id: int | None = None
    parent_check: ParentCheck | None = None

    def __post_init__(self) -> None:
        if not self.complete and (self.ids or self.excluded or self.parent_check):
            raise ValueError("A capped result allows nothing, so the caller fails closed.")
        if self.creator_exempt and self.creator_user_id is None:
            raise ValueError("A creator exemption needs the creator's user id.")

    @property
    def restricts(self) -> bool:
        """Whether applying the result can remove rows."""
        return not (self.excluded and not self.ids) or self.parent_check is not None

    def allows(self, id: str, *, created_by_user_id: int | None = None) -> bool:
        """Whether one resource is allowed. Same rule as the QuerySet and HogQL adapters, for one object.

        It cannot read the parent's rules, so it raises when `parent_check` is set. Use `check` for that row.
        """
        if self.parent_check is not None:
            raise ValueError("The parent's rules can hide this row, so check it with `check` and its parent.")
        if not self.complete:
            return False
        if self.creator_exempt and created_by_user_id == self.creator_user_id:
            return True
        return (id in self.ids) != self.excluded


@dataclass(frozen=True, kw_only=True)
class Explanation:
    """The decision of one check, and the rules it went through to reach it, in order."""

    allowed: bool
    path: tuple[str, ...]
