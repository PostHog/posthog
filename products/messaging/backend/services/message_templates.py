from collections.abc import Callable
from copy import deepcopy
from typing import Any
from uuid import UUID

from django.db import models, transaction
from django.db.models.fields.json import KT
from django.db.models.functions import Cast
from django.utils import timezone

from posthog.api.tagged_item import current_tag_names, replace_tags_on_object, set_tags_on_object
from posthog.models import TaggedItem
from posthog.models.tag import tagify
from posthog.models.utils import strict_fetch

from products.cdp.backend.validation import build_html_wrap_design, html_wrap_design_needs_refresh
from products.messaging.backend.facade.contracts import EmailTemplateSummary, MessageTemplateListFilter
from products.messaging.backend.models import MessageCategory, MessageTemplate
from products.messaging.backend.services.design_operations import EMAIL_DOCUMENT_DESIGN_KEY, without_email_document


def get_email_content(team_id: int, template_id: UUID) -> dict | None:
    template = MessageTemplate.objects.filter(team_id=team_id, id=template_id, deleted=False).first()
    email_content = (template.content or {}).get("email") if template else None
    return email_content if isinstance(email_content, dict) else None


def list_email_summaries(team_id: int, *, limit: int) -> list[EmailTemplateSummary]:
    """The team's newest email templates that have a subject and a body. Only the subject leaves the database, so a
    large saved design is never loaded for a listing."""
    rows = (
        MessageTemplate.objects.filter(team_id=team_id, deleted=False, type="email")
        .annotate(subject=KT("content__email__subject"), html=KT("content__email__html"))
        .exclude(subject__isnull=True)
        .exclude(subject="")
        .exclude(html__isnull=True)
        .exclude(html="")
        .order_by("-created_at")
        .values_list("id", "name", "subject")[:limit]
    )
    return [EmailTemplateSummary(id=id, name=name or "", subject=subject) for id, name, subject in rows]


def _templates(team_ids: list[int] | None) -> models.QuerySet[MessageTemplate]:
    queryset = MessageTemplate.objects.all()
    return queryset.filter(team_id__in=team_ids) if team_ids else queryset


def find_ids_containing(text: str, *, team_ids: list[int] | None, template_id: str | None) -> list[UUID]:
    queryset = _templates(team_ids)
    if template_id:
        queryset = queryset.filter(id=template_id)
    return list(_containing(queryset, text).order_by("id").values_list("id", flat=True))


def find_team_ids_containing(text: str) -> set[int]:
    return set(_containing(_templates(None), text).values_list("team_id", flat=True).distinct())


def _containing(queryset: models.QuerySet[MessageTemplate], text: str) -> models.QuerySet[MessageTemplate]:
    # The text casts stay in the WHERE clause, so the scan never returns a full copy of each content blob.
    return queryset.annotate(
        _text_content=Cast("content", models.TextField()),
        _text_draft=Cast("draft_content", models.TextField()),
    ).filter(models.Q(_text_content__contains=text) | models.Q(_text_draft__contains=text))


def rewrite_content(
    template_id: UUID, rewrite: Callable[[Any], tuple[Any, int]], *, team_ids: list[int] | None, dry_run: bool
) -> int:
    if dry_run:
        template = _templates(team_ids).get(pk=template_id)
        return sum(rewrite(getattr(template, field))[1] for field in _CONTENT_FIELDS)

    # Read the row again under a row lock, so a concurrent save is not overwritten with a stale blob.
    with transaction.atomic():
        template = _templates(team_ids).select_for_update().get(pk=template_id)
        changed: list[str] = []
        occurrences = 0
        for field in _CONTENT_FIELDS:
            value = getattr(template, field)
            if value is None:
                continue
            new_value, found = rewrite(value)
            if found:
                setattr(template, field, new_value)
                changed.append(field)
                occurrences += found
        if not occurrences:
            return 0
        # updated_at is auto_now, so listing it bumps it. The editor's stale-write check reads it.
        template.save(update_fields=[*changed, "updated_at"])
    return occurrences


# An unpublished draft becomes the sent content when it is published, so it is rewritten too.
_CONTENT_FIELDS = ("content", "draft_content")


def _with_tags(queryset: models.QuerySet[MessageTemplate]) -> models.QuerySet[MessageTemplate]:
    # The contract reads prefetched_tags, so a page costs one tag query rather than one per row.
    return queryset.prefetch_related(
        models.Prefetch("tagged_items", queryset=TaggedItem.objects.select_related("tag"), to_attr="prefetched_tags")
    )


def team_templates(team_id: int, filters: MessageTemplateListFilter) -> models.QuerySet[MessageTemplate]:
    queryset = _filtered(MessageTemplate.objects.filter(team_id=team_id, deleted=False), filters)
    # The pk tiebreak keeps pages stable, as the mixin ordering did for the queryset view.
    return _with_tags(queryset).order_by("-created_at", "-pk")


def _filtered(
    queryset: models.QuerySet[MessageTemplate], filters: MessageTemplateListFilter
) -> models.QuerySet[MessageTemplate]:
    if filters.transactional is not None:
        queryset = queryset.filter(transactional_hog_flow_id__isnull=not filters.transactional)
    if filters.created_by_id is not None:
        queryset = queryset.filter(created_by_id=filters.created_by_id)
    if filters.template_type == "push":
        queryset = queryset.filter(type="push")
    elif filters.template_type == "email":
        queryset = queryset.exclude(type="push")
    if filters.tags:
        queryset = queryset.filter(
            pk__in=queryset.filter(tagged_items__tag__name__in=[tagify(tag) for tag in filters.tags]).values("pk")
        )
    if filters.search:
        queryset = queryset.filter(
            models.Q(name__icontains=filters.search)
            | models.Q(description__icontains=filters.search)
            | models.Q(pk__in=queryset.filter(tagged_items__tag__name__icontains=filters.search).values("pk"))
        )
    return queryset


def team_basic_templates(team_id: int, filters: MessageTemplateListFilter) -> models.QuerySet[MessageTemplate]:
    return strict_fetch(
        team_templates(team_id, filters)
        .defer("content", "draft_content")
        .annotate(has_draft=models.ExpressionWrapper(models.Q(draft_content__isnull=False), models.BooleanField()))
    )


def team_template(team_id: int, template_id: UUID | str) -> MessageTemplate:
    return MessageTemplate.objects.get(team_id=team_id, deleted=False, pk=template_id)


def team_template_with_any_category(team_id: int, template_id: UUID | str) -> MessageTemplate:
    return MessageTemplate.objects.select_related("message_category").get(
        team_id=team_id, deleted=False, pk=template_id
    )


def category_id_for_team(team_id: int, category_id: Any) -> UUID:
    # Not filtered on deleted, as the related field this serves never was.
    return MessageCategory.objects.get(team_id=team_id, pk=category_id).pk


def _apply_fields(template: MessageTemplate, fields: dict[str, Any]) -> None:
    for attr, value in fields.items():
        setattr(template, "message_category_id" if attr == "message_category" else attr, value)


def with_editor_design(email: dict[str, Any]) -> dict[str, Any]:
    """The email with a design that holds its html, so the visual editor can open a template written as html."""
    if email.get("html") and html_wrap_design_needs_refresh(email["html"], email.get("design")):
        return {**email, "design": build_html_wrap_design(email["html"])}
    return email


def without_stale_email_document(email: dict[str, Any], previous_email: Any) -> dict[str, Any]:
    """Drops the new editor's document when it no longer describes the email, and the html when it wasn't rendered again.

    The new editor reopens an email from its document. An agent edits only the design, so the stored document would
    reopen the email as it was before the edit. If the agent also sent back the stored html, that html shows the old
    email too, so it's dropped and rendered again from the edited design. A document sent without html can't be
    checked against it, so it's dropped as well."""
    design = email.get("design")
    if not isinstance(design, dict):
        return email
    previous: dict[str, Any] = previous_email if isinstance(previous_email, dict) else {}
    stored_design = previous.get("design")
    previous_design: dict[str, Any] = stored_design if isinstance(stored_design, dict) else {}
    stored_document = previous_design.get(EMAIL_DOCUMENT_DESIGN_KEY)
    document = design.get(EMAIL_DOCUMENT_DESIGN_KEY)
    edited_without_document = (
        stored_document is not None
        and document in (None, stored_document)
        and _without_document(previous_design) != _without_document(design)
    )
    if not edited_without_document and (document is None or email.get("html")):
        return email
    email = {**email, "design": without_email_document(design)}
    renderable = bool(_without_document(design).get("body"))
    if edited_without_document and renderable and email.get("html") == previous.get("html"):
        email.pop("html", None)
    return email


def _without_document(design: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in design.items() if key != EMAIL_DOCUMENT_DESIGN_KEY}


def create_template(team_id: int, created_by_id: int | None, fields: dict[str, Any]) -> MessageTemplate:
    fields = dict(fields)
    tags = fields.pop("tags", None)
    with transaction.atomic():
        template = MessageTemplate(team_id=team_id, created_by_id=created_by_id)
        _apply_fields(template, fields)
        template.save(force_insert=True)
        if tags:
            set_tags_on_object(tags, template)
    return template


def update_template(team_id: int, template_id: UUID | str, fields: dict[str, Any]) -> MessageTemplate:
    fields = dict(fields)
    tags = fields.pop("tags", None)
    with transaction.atomic():
        template = team_template(team_id, template_id)
        # The editor sends the tags with every save, so only write them when they change.
        tags_changed = tags is not None and {tagify(tag) for tag in tags} != current_tag_names(template)
        # Tags live on their own rows. Saving the template too would write back every column this
        # read saw, so a tag edit would overwrite content a concurrent publish had just committed.
        if fields:
            if (
                "sensitive" in fields
                and fields["sensitive"] != template.sensitive
                and "click_tracking_enabled" not in fields
            ):
                fields["click_tracking_enabled"] = None
            _apply_fields(template, fields)
            template.save()
        if tags_changed:
            replace_tags_on_object(tags, template)
    return template


def save_draft(team_id: int, template_id: UUID | str, draft: dict[str, Any] | None) -> MessageTemplate:
    # Writes only the draft, so a draft save that races a publish, a delete or a conversion can't undo it.
    MessageTemplate.objects.filter(team_id=team_id, deleted=False, pk=template_id).update(
        draft_content=draft, updated_at=timezone.now()
    )
    return team_template(team_id, template_id)


def edit_content_locked(
    team_id: int, template_id: UUID | str, edit: Callable[[dict[str, Any]], dict[str, Any]]
) -> MessageTemplate:
    with transaction.atomic():
        # nosemgrep: idor-lookup-without-team (re-fetch of an already team-scoped template, locked for update)
        locked = MessageTemplate.objects.select_for_update().get(pk=team_template(team_id, template_id).pk)
        locked.content = edit(deepcopy(locked.content or {}))
        locked.save()
    return locked
