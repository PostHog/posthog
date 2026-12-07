from typing import Any

from django.db import IntegrityError, transaction
from django.db.models import F

from rest_framework.serializers import ValidationError as DRFValidationError

from posthog.dataclasses import frozen
from posthog.models import Team, User

from ..marketplace.packaging import SPEC_DESCRIPTION_MAX_LENGTH
from ..models.community_skills import CommunitySkill, CommunitySkillKind, CommunitySkillVote
from ..models.skills import LLMSkill
from .skill_serializers import validate_allowed_tool, validate_new_skill_name_value, validate_skill_file_path
from .skill_services import HARNESS_OWNED_METADATA_KEYS, MAX_SKILL_FILE_BYTES, create_skill
from .skill_template_services import parse_template_variables, render_template_skill

# Namespaces where PostHog auto-registers and runs a skill under privileged scopes on an enrolled
# team: Signals scouts on the scout coordinator, ReviewHog's review skills on a team's first PR
# review. An install landing on one of these names would auto-run a contributor's instructions
# against the installing team, so the whole prefix is reserved — the canonical skills in each
# namespace are seeded through their own authorized path and never arrive via install. Reserving by
# prefix rather than by exact canonical name keeps this module free of a cross-product import
# (`products.review_hog` already depends on `products.skills`, so the reverse edge is a cycle) and
# can't drift as either namespace grows. A community skill named in one of these spaces is still
# installable under a different `new_name`.
RESERVED_INSTALL_NAME_PREFIXES: dict[str, str] = {
    "signals-scout-": "PostHog-managed Signals scouts",
    "review-hog-": "PostHog-managed review skills",
}


class CommunitySkillNotFoundError(Exception):
    pass


class CommunitySkillNotInstallableError(Exception):
    """The entry is not something the install path can copy into a team as a plain skill.

    A scout is the only case today: it runs on a schedule under privileged scopes, so it goes to the
    Signals scout-create form instead of becoming an inert LLMSkill under some unreserved name.
    """

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)


class CommunitySkillInvalidPayloadError(Exception):
    """The synced catalog entry can't be safely copied into a team — a traversal/reserved file path,
    oversized content, a whitespace-bearing tool name, an empty body, or a reserved privileged namespace.
    Surfaced as a 400 rather than persisting a malformed team skill."""

    def __init__(self, detail: str) -> None:
        self.detail = detail
        super().__init__(detail)


def get_community_skill_by_slug(slug: str) -> CommunitySkill | None:
    return CommunitySkill.objects.filter(slug=slug, deleted=False).first()


def community_skill_listed_publisher_key(slug: str) -> str | None:
    """The publisher key of the catalog row for this slug, or None when the catalog never listed it.

    Removed entries count. Sync restores a removed entry's row when its slug is published again, and
    that row keeps its install count and votes, so a removed slug is not free for another publisher.
    """
    return CommunitySkill.objects.filter(slug=slug).values_list("publisher_key", flat=True).first()


def _first_error_detail(err: DRFValidationError) -> str:
    detail = err.detail
    if isinstance(detail, list) and detail:
        return str(detail[0])
    return str(detail)


def _validate_installable_files(source: CommunitySkill) -> list[dict[str, str]]:
    """Re-run the same path/size guards as the regular skill create/import flows.

    create_skill only checks file count and exact-duplicate paths, so without this a catalog file
    shipping `../x`, a reserved name, control characters, or oversized content would be persisted
    into the team skill and later corrupt exports or marketplace clones.
    """
    validated: list[dict[str, str]] = []
    for f in source.files.all():
        try:
            path = validate_skill_file_path(f.path)
        except DRFValidationError as err:
            raise CommunitySkillInvalidPayloadError(
                f"Bundled file '{f.path}' is invalid: {_first_error_detail(err)}"
            ) from err
        if len(f.content.encode("utf-8")) > MAX_SKILL_FILE_BYTES:
            raise CommunitySkillInvalidPayloadError(f"Bundled file '{path}' exceeds the size limit.")
        validated.append({"path": path, "content": f.content, "content_type": f.content_type})
    return validated


def install_community_skill(
    *,
    team: Team,
    user: User,
    slug: str,
    new_name: str | None = None,
    variables: dict[str, str] | None = None,
) -> LLMSkill:
    """Copy a community skill into a team as a regular LLMSkill and bump its install counter.

    When the community skill is a template (its metadata declares `variables`), the user-supplied
    `variables` are bound into the body and bundled files before the LLMSkill is created.

    Raises CommunitySkillNotFoundError if the slug is unknown, CommunitySkillNotInstallableError if
    the entry is a scout rather than a skill, LLMSkillDuplicateNameConflictError
    if the target name already exists in the team, CommunitySkillInvalidPayloadError if the catalog
    entry can't be safely installed, and MissingTemplateVariableError /
    UnknownTemplatePlaceholderError on template render failures.
    """
    community_skill = get_community_skill_by_slug(slug)
    if community_skill is None:
        raise CommunitySkillNotFoundError()

    if community_skill.kind == CommunitySkillKind.SCOUT:
        raise CommunitySkillNotInstallableError(
            "This is a scout, so it isn't installed as a skill. Set it up from the store and it opens "
            "the scout form with its instructions and schedule filled in."
        )

    try:
        target_name = validate_new_skill_name_value(new_name or community_skill.slug)
    except DRFValidationError as err:
        raise CommunitySkillInvalidPayloadError(_first_error_detail(err)) from err

    for prefix, owner in RESERVED_INSTALL_NAME_PREFIXES.items():
        if target_name.startswith(prefix):
            raise CommunitySkillInvalidPayloadError(
                f"That name is reserved for {owner} and can't be used for a community install."
            )

    for tool in community_skill.allowed_tools or []:
        try:
            validate_allowed_tool(tool)
        except DRFValidationError as err:
            raise CommunitySkillInvalidPayloadError(_first_error_detail(err)) from err

    with transaction.atomic():
        # Lock the catalog row so a concurrent sync can't replace the body/metadata after we read
        # them but before we copy the files — otherwise the install could be a hybrid of two
        # revisions. create_skill + the counter bump then commit together or not at all.
        locked = CommunitySkill.objects.select_for_update().get(pk=community_skill.pk)
        # A concurrent sync could have soft-deleted the row between the initial lookup and this lock;
        # a PK query still returns it, so recheck under the lock rather than installing a removed skill.
        if locked.deleted:
            raise CommunitySkillNotFoundError()
        if locked.kind == CommunitySkillKind.SCOUT:
            raise CommunitySkillNotInstallableError(
                "This is a scout, so it isn't installed as a skill. Set it up from the store."
            )
        if not (locked.body or "").strip():
            raise CommunitySkillInvalidPayloadError("This community skill has no instructions and can't be installed.")
        # A blank description passes the sync's length-only check but later makes the installed skill
        # fail export validation, so reject it here rather than persisting an un-exportable skill.
        if not (locked.description or "").strip():
            raise CommunitySkillInvalidPayloadError("This community skill has no description and can't be installed.")
        if len(locked.description) > SPEC_DESCRIPTION_MAX_LENGTH:
            raise CommunitySkillInvalidPayloadError(
                f"This community skill has a description longer than {SPEC_DESCRIPTION_MAX_LENGTH} characters. "
                "Ask its publisher to shorten it before installing."
            )
        files = _validate_installable_files(locked)
        body = locked.body

        # Stamp provenance so an installed skill can be traced back to its community source, but
        # first drop any harness-owned keys the catalog entry might carry. ReviewHog's prune keys on
        # `seeded_by`, so a catalog entry carrying it could make a freshly installed skill disappear
        # on the next review sync.
        metadata: dict[str, Any] = {
            **{k: v for k, v in (locked.metadata or {}).items() if k not in HARNESS_OWNED_METADATA_KEYS},
            "community_skill_slug": locked.slug,
            "community_skill_id": str(locked.id),
        }

        template_variables = parse_template_variables(locked.metadata)
        if template_variables:
            rendered = render_template_skill(
                variables=template_variables,
                body=locked.body,
                files=files,
                supplied=variables,
            )
            body = rendered.body
            files = rendered.files
            # The instantiated skill is a concrete skill, not a template — drop the variable schema and
            # record what it was rendered from so a re-render stays deterministic.
            metadata.pop("variables", None)
            metadata["instantiated_from"] = f"{locked.slug}@{locked.source_sha}"
            metadata["variable_bindings"] = rendered.bindings

        installed = create_skill(
            team,
            user=user,
            name=target_name,
            description=locked.description,
            body=body,
            license=locked.license,
            compatibility=locked.compatibility,
            allowed_tools=locked.allowed_tools,
            metadata=metadata,
            files=files or None,
        )

        CommunitySkill.objects.filter(pk=locked.pk).update(install_count=F("install_count") + 1)
    return installed


@frozen
class RenderedCommunitySkill:
    """A catalog entry with its template variables bound, ready to prefill a create form."""

    slug: str
    kind: str
    name: str
    description: str
    body: str
    scout_config: dict[str, Any]
    variable_bindings: dict[str, str]


def render_community_skill(*, slug: str, variables: dict[str, str] | None = None) -> RenderedCommunitySkill:
    """Bind a catalog entry's template variables and return the text a create form starts from.

    Rendering server-side keeps the substitution rules in one place — a client that spliced values
    into the body itself would drift from what install produces for the same template. This creates
    nothing: the caller reviews the result and submits it through the product's own create path.

    Raises CommunitySkillNotFoundError if the slug is unknown, CommunitySkillInvalidPayloadError if
    the entry has no instructions, and the TemplateRenderError subclasses on render failures.
    """
    community_skill = get_community_skill_by_slug(slug)
    if community_skill is None:
        raise CommunitySkillNotFoundError()
    if not (community_skill.body or "").strip():
        raise CommunitySkillInvalidPayloadError("This community skill has no instructions.")

    body = community_skill.body
    bindings: dict[str, str] = {}
    template_variables = parse_template_variables(community_skill.metadata)
    if template_variables:
        rendered = render_template_skill(
            variables=template_variables,
            body=body,
            # A scout carries no bundled files (sync refuses them), and a skill's files are copied in
            # by install rather than shown on a create form, so only the body is rendered here.
            files=[],
            supplied=variables,
        )
        body = rendered.body
        bindings = rendered.bindings

    return RenderedCommunitySkill(
        slug=community_skill.slug,
        kind=community_skill.kind,
        name=community_skill.name,
        description=community_skill.description,
        body=body,
        scout_config=community_skill.scout_config or {},
        variable_bindings=bindings,
    )


def toggle_community_skill_vote(*, slug: str, user: User) -> tuple[int, bool]:
    """Add or remove the user's upvote. Returns (vote_count, has_voted) after the toggle."""
    community_skill = get_community_skill_by_slug(slug)
    if community_skill is None:
        raise CommunitySkillNotFoundError()

    with transaction.atomic():
        existing = CommunitySkillVote.objects.filter(skill=community_skill, user=user).first()
        if existing is not None:
            existing.delete()
            has_voted = False
        else:
            try:
                # Nested atomic → a SAVEPOINT: if a concurrent request inserted the vote first, the
                # IntegrityError rolls back only to here, leaving the outer transaction healthy so
                # the count() below still runs (a bare except would poison the whole transaction).
                with transaction.atomic():
                    CommunitySkillVote.objects.create(skill=community_skill, user=user)
                has_voted = True
            except IntegrityError:
                # Concurrent request created the vote first — converge on the "voted" state.
                has_voted = True
        vote_count = CommunitySkillVote.objects.filter(skill=community_skill).count()

    return vote_count, has_voted
