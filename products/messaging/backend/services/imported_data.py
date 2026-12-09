"""Writes data imported from another messaging tool. Re-importing never undoes a change made in PostHog.

Every writer here adds what is missing and leaves deleted rows alone: someone may have removed that address from the
list, opted that person back in, or deleted that category on purpose. A block the other tool made after the address was
removed here is new, so it applies.
"""

from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import field, replace
from datetime import UTC, datetime

from django.db import connection, transaction
from django.db.models.functions import Lower
from django.utils import timezone

from posthog.dataclasses import frozen
from posthog.models.scoping.manager import resolve_effective_team_id

from products.messaging.backend.models.email_hard_bounce import GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC
from products.messaging.backend.models.message_category import MessageCategory, MessageCategoryType
from products.messaging.backend.models.message_preferences import MessageRecipientPreference, PreferenceStatus
from products.messaging.backend.models.message_suppression import MessageSuppression, SuppressionSource
from products.messaging.backend.models.message_template import MessageTemplate
from products.messaging.backend.models.transactional_email_key import TransactionalEmailKey

# Postgres takes at most 65,535 values in one query, so a large list is looked up and written in parts.
LOOKUP_CHUNK_SIZE = 10_000


@frozen
class ImportedSuppression:
    identifier: str
    source: SuppressionSource
    reason: str
    # When the other tool suppressed the address, or None when it doesn't say.
    suppressed_at: datetime | None = None
    diagnostic: str | None = None
    # The other tool blocked transactional email to the address too. A bounce always does.
    blocks_transactional: bool = False

    @property
    def blocks_all_email(self) -> bool:
        return self.source == SuppressionSource.BOUNCE or self.blocks_transactional


@frozen
class SuppressionImportResult:
    added: Mapping[SuppressionSource, int]
    already_present: int
    # Removed in PostHog and still blocked in the other tool, which doesn't say it blocked them after the removal. Also
    # counted in `already_present`.
    kept_removed: int = 0

    @property
    def total_added(self) -> int:
        return sum(self.added.values())


@frozen
class ImportedCategory:
    key: str
    name: str
    description: str = ""
    # What the preferences page shows recipients. None shows `description`, for tools that show it to recipients too.
    public_description: str | None = None


@frozen
class CategoryImportResult:
    # The category id for every key, new or not. A category someone deleted is left out, so nothing opts out of it.
    ids_by_key: Mapping[str, str]
    created: int
    # Mapped to a live category of another key with the same name, instead of being created.
    matched: int
    already_present: int
    # The matched ones by key, for the run to save, so a later import still finds them after a rename.
    matches: Mapping[str, str] = field(default_factory=dict)


def import_suppressions(
    team_id: int, imported: Iterable[ImportedSuppression], created_by_id: int | None
) -> SuppressionImportResult:
    """Suppress the addresses that have no row yet, or only a row counting soft bounces.

    A bounce blocks every email, because the other tool lists one only for an address that can't receive mail, so it
    also marks a row that soft bounces suppressed without blocking transactional email. A record the other tool blocked
    transactional email to blocks it here too. Nothing here writes to the global hard-bounce list: one team's list must
    not block addresses for every other team. A row someone removed stays removed, unless the other tool blocked the
    address after the removal.
    """
    # bulk_create skips the save() that moves a child environment's rows to its parent project.
    effective_team_id = resolve_effective_team_id(team_id)
    # The send path takes a bounce row with this diagnostic for a copy of a global hold, and releases it with the hold.
    by_identifier = {
        record.identifier: replace(record, diagnostic=None)
        if record.diagnostic == GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC
        else record
        for record in imported
    }
    suppressions = MessageSuppression.objects.for_team(effective_team_id, canonical=True)
    with transaction.atomic():
        # The lock stops a bounce PostHog records meanwhile from being overwritten with what this read saw.
        existing = {
            row.identifier: row
            for row in suppressions.filter(identifier__in=list(by_identifier))
            .order_by("identifier")
            .select_for_update()
        }
        now = timezone.now()
        new_rows = [
            MessageSuppression(
                team_id=effective_team_id,
                identifier=identifier,
                source=record.source,
                reason=record.reason,
                suppressed=True,
                suppressed_at=record.suppressed_at or now,
                last_bounce_at=record.suppressed_at if record.source == SuppressionSource.BOUNCE else None,
                last_bounce_diagnostic=record.diagnostic,
                hard_bounced_at=(record.suppressed_at or now) if record.blocks_all_email else None,
                created_by_id=created_by_id,
            )
            # Sorted so concurrent imports take the unique-index locks in the same order and can't deadlock.
            for identifier, record in sorted(by_identifier.items())
            if identifier not in existing
        ]
        # ignore_conflicts covers an address the bounce feedback inserts between the read above and this write.
        suppressions.bulk_create(new_rows, batch_size=500, ignore_conflicts=True)
        inserted = set(suppressions.filter(pk__in=[row.pk for row in new_rows]).values_list("identifier", flat=True))
        # Those rows go through the same merge as the ones read above, so a soft bounce written meanwhile still ends up
        # suppressed.
        lost = sorted({row.identifier for row in new_rows} - inserted)
        existing.update(
            (row.identifier, row)
            for row in suppressions.filter(identifier__in=lost).order_by("identifier").select_for_update()
        )

        changed = []
        newly_suppressed: list[str] = []
        kept_removed = 0
        for identifier, row in existing.items():
            record = by_identifier[identifier]
            if row.deleted:
                # Removing a row stamps updated_at, so a block from after it is a new one.
                if record.suppressed_at is None or _aware(record.suppressed_at) <= row.updated_at:
                    kept_removed += 1
                    continue
                row.deleted = False
                row.updated_at = now
            # Someone added it by hand and owns its source and reason. A block from the other tool still stops
            # transactional email to it, as a hard bounce PostHog sees itself does.
            if row.suppressed and row.source == SuppressionSource.MANUAL:
                if record.blocks_all_email and row.hard_bounced_at is None:
                    row.hard_bounced_at = record.suppressed_at or now
                    changed.append(row)
                continue
            bounced_at = record.suppressed_at or now
            # A copy of a global bounce hold goes when the hold lapses, so the imported record replaces it and stays.
            global_copy = row.source == SuppressionSource.BOUNCE and (
                row.last_bounce_diagnostic == GLOBAL_HARD_BOUNCE_COPY_DIAGNOSTIC
            )
            if global_copy:
                row.last_bounce_diagnostic = None
                row.hard_bounced_at = None
            if not row.suppressed or global_copy:
                row.suppressed = True
                row.source = record.source
                row.reason = record.reason
                row.suppressed_at = bounced_at
                newly_suppressed.append(identifier)
            elif row.reason == record.reason and not row.last_bounce_diagnostic and record.suppressed_at:
                row.suppressed_at = record.suppressed_at
            # A complaint row keeps its source and reason, but a bounce still stops transactional email to it, as it does
            # when PostHog sees the bounce itself.
            elif not (record.blocks_all_email and row.hard_bounced_at is None):
                continue
            if record.source == SuppressionSource.BOUNCE:
                row.last_bounce_at = record.suppressed_at or row.last_bounce_at
            if record.blocks_all_email:
                row.hard_bounced_at = row.hard_bounced_at or bounced_at
            row.last_bounce_diagnostic = row.last_bounce_diagnostic or record.diagnostic
            changed.append(row)
        suppressions.bulk_update(
            changed,
            [
                "deleted",
                "updated_at",
                "suppressed",
                "source",
                "reason",
                "suppressed_at",
                "last_bounce_at",
                "last_bounce_diagnostic",
                "hard_bounced_at",
            ],
            batch_size=500,
        )

    added = Counter(by_identifier[identifier].source for identifier in [*inserted, *newly_suppressed])
    return SuppressionImportResult(
        added=added,
        already_present=len(by_identifier) - len(inserted) - len(newly_suppressed),
        kept_removed=kept_removed,
    )


def _aware(value: datetime) -> datetime:
    return value if timezone.is_aware(value) else value.replace(tzinfo=UTC)


def import_opt_outs(team_id: int, opt_outs: Mapping[str, Iterable[str]], created_by_id: int | None) -> int:
    """Opt each address out of its categories, and return how many addresses gained an opt-out.

    A choice already stored for a category stays, so a person opted back in here isn't opted out again.
    """
    return len(import_opt_outs_changed(team_id, opt_outs, created_by_id))


def import_opt_outs_changed(team_id: int, opt_outs: Mapping[str, Iterable[str]], created_by_id: int | None) -> set[str]:
    """Like `import_opt_outs`, but returns the addresses that gained an opt-out."""
    patches = {
        identifier: {str(category_id): PreferenceStatus.OPTED_OUT.value for category_id in category_ids}
        for identifier, category_ids in opt_outs.items()
    }
    patches = {identifier: patch for identifier, patch in patches.items() if patch}
    identifiers = sorted(patches)
    changed: set[str] = set()
    for start in range(0, len(identifiers), LOOKUP_CHUNK_SIZE):
        chunk = {identifier: patches[identifier] for identifier in identifiers[start : start + LOOKUP_CHUNK_SIZE]}
        changed |= _import_opt_out_chunk(team_id, chunk, created_by_id)
    return changed


def count_kept_opt_ins(team_id: int, opt_outs: Mapping[str, Iterable[str]]) -> int:
    """How many of these addresses stay opted in to a category the provider opted them out of, because PostHog keeps a
    choice it already has."""
    wanted = {identifier: {str(category_id) for category_id in ids} for identifier, ids in opt_outs.items()}
    identifiers = sorted(identifier for identifier, ids in wanted.items() if ids)
    kept = 0
    for start in range(0, len(identifiers), LOOKUP_CHUNK_SIZE):
        rows = MessageRecipientPreference.objects.filter(
            team_id=team_id, identifier__in=identifiers[start : start + LOOKUP_CHUNK_SIZE], deleted=False
        ).values_list("identifier", "preferences")
        kept += sum(
            1
            for identifier, preferences in rows
            if any((preferences or {}).get(key) == PreferenceStatus.OPTED_IN.value for key in wanted[identifier])
        )
    return kept


def _import_opt_out_chunk(team_id: int, patches: Mapping[str, dict[str, str]], created_by_id: int | None) -> set[str]:
    preferences = MessageRecipientPreference.objects.filter(team_id=team_id)
    with transaction.atomic():
        stored = set(preferences.filter(identifier__in=list(patches)).values_list("identifier", flat=True))
        new_rows = [
            MessageRecipientPreference(
                team_id=team_id, identifier=identifier, preferences=patch, created_by_id=created_by_id
            )
            for identifier, patch in sorted(patches.items())
            if identifier not in stored
        ]
        # ignore_conflicts covers a row another request inserts after the read above. The merge below still reaches it.
        MessageRecipientPreference.objects.bulk_create(new_rows, batch_size=500, ignore_conflicts=True)
        inserted = set(preferences.filter(pk__in=[row.pk for row in new_rows]).values_list("identifier", flat=True))

        now = timezone.now()
        merged = []
        for row in preferences.select_for_update().filter(identifier__in=list(patches)).order_by("identifier"):
            current = row.preferences or {}
            patch = patches[row.identifier]
            if row.deleted or all(key in current for key in patch):
                continue
            # The stored side wins, so a choice already made here is kept.
            row.preferences = {**patch, **current}
            row.updated_at = now
            merged.append(row)
        MessageRecipientPreference.objects.bulk_update(merged, ["preferences", "updated_at"], batch_size=500)
    return inserted | {row.identifier for row in merged}


def carry_opt_outs(team_id: int, addresses: Iterable[str], created_by_id: int | None) -> int:
    """Give every spelling of each address the opt-outs stored under any of its spellings, because a send matches the
    exact address it names.

    `addresses` holds each spelling the import saw, from the provider or from the person it matched. A spelling an
    opt-out was stored under counts too.
    """
    spellings: dict[str, set[str]] = {}
    for address in addresses:
        spellings.setdefault(address.lower(), set()).add(address)
    if not spellings:
        return 0
    opted_out: dict[str, set[str]] = {}
    lowered_addresses = sorted(spellings)
    for start in range(0, len(lowered_addresses), LOOKUP_CHUNK_SIZE):
        stored = (
            MessageRecipientPreference.objects.filter(team_id=team_id, deleted=False)
            .annotate(lowered=Lower("identifier"))
            .filter(lowered__in=lowered_addresses[start : start + LOOKUP_CHUNK_SIZE])
            .values_list("lowered", "identifier", "preferences")
        )
        for lowered, identifier, preferences in stored.iterator(chunk_size=2000):
            spellings[lowered].add(identifier)
            opted_out.setdefault(lowered, set()).update(
                category_id
                for category_id, status in (preferences or {}).items()
                if status == PreferenceStatus.OPTED_OUT.value
            )
    return import_opt_outs(
        team_id,
        {spelling: categories for lowered, categories in opted_out.items() for spelling in spellings[lowered]},
        created_by_id,
    )


def _name_match_key(name: str) -> str:
    return " ".join(name.split()).casefold()


def _tool_prefix(key: str) -> str:
    # Every importer's keys start with its own prefix, such as `mailgun_` or `sendgrid_`.
    return key.split("_", 1)[0] + "_"


@frozen
class _LiveCategory:
    key: str
    id: str


def _live_marketing_categories_by_name(team_id: int) -> dict[str, list[_LiveCategory]]:
    """Each live marketing category by its name, ignoring case and spacing, oldest first."""
    rows: dict[str, list[_LiveCategory]] = {}
    categories = MessageCategory.objects.filter(
        team_id=team_id, deleted=False, category_type=MessageCategoryType.MARKETING
    ).order_by("created_at", "id")
    for key, name, category_id in categories.values_list("key", "name", "id"):
        rows.setdefault(_name_match_key(name), []).append(_LiveCategory(key=key or "", id=str(category_id)))
    return rows


def _name_match(
    by_name: Mapping[str, list[_LiveCategory]], category: ImportedCategory, claimed: set[str]
) -> str | None:
    """A live marketing category from elsewhere with this name that no other key from the same tool follows yet. Two
    lists or groups with one name in the same tool are separate choices there, so they stay separate here."""
    prefix = _tool_prefix(category.key)
    category_id = next(
        (
            live.id
            for live in by_name.get(_name_match_key(category.name), [])
            if not live.key.startswith(prefix) and live.id not in claimed
        ),
        None,
    )
    if category_id:
        claimed.add(category_id)
    return category_id


def _saved_matches(team_id: int, keys: Iterable[str], saved: Mapping[str, str]) -> dict[str, str]:
    """The live marketing category an earlier import matched each key to, whatever it is called now."""
    wanted = {key: saved[key] for key in keys if key in saved}
    if not wanted:
        return {}
    live = {
        str(category_id)
        for category_id in MessageCategory.objects.filter(
            team_id=team_id,
            id__in=list(set(wanted.values())),
            deleted=False,
            category_type=MessageCategoryType.MARKETING,
        ).values_list("id", flat=True)
    }
    return {key: category_id for key, category_id in wanted.items() if category_id in live}


def existing_category_ids(
    team_id: int, categories: Iterable[ImportedCategory], saved_matches: Mapping[str, str] | None = None
) -> dict[str, str]:
    """The id each category maps to without creating anything: the category an earlier import matched it to, else its
    own live category, else a live marketing category from elsewhere with its name. A category someone deleted in
    PostHog maps to nothing."""
    by_key = {category.key: category for category in categories}
    from_saved = _saved_matches(team_id, by_key, saved_matches or {})
    by_key = {key: category for key, category in by_key.items() if key not in from_saved}
    rows = MessageCategory.objects.filter(team_id=team_id, key__in=list(by_key)).values_list("key", "id", "deleted")
    ids: dict[str, str] = {}
    for key, category_id, deleted in rows:
        by_key.pop(key)
        if not deleted:
            ids[key] = str(category_id)
    return ids | _matched_by_name(team_id, by_key, saved_matches or {}) | from_saved


def _matched_by_name(
    team_id: int, missing: Mapping[str, ImportedCategory], saved_matches: Mapping[str, str]
) -> dict[str, str]:
    if not missing:
        return {}
    by_name = _live_marketing_categories_by_name(team_id)
    claimed = set(saved_matches.values())
    return {
        key: category_id
        for key, category in sorted(missing.items())
        if (category_id := _name_match(by_name, category, claimed))
    }


def import_categories(
    team_id: int,
    categories: Iterable[ImportedCategory],
    created_by_id: int | None,
    saved_matches: Mapping[str, str] | None = None,
) -> CategoryImportResult:
    """Create the marketing categories that don't exist yet. An existing one keeps any edit made to it.

    A category whose name matches a live marketing category from elsewhere, such as one made by hand or imported from
    another tool, is mapped to that one instead of being created, so importing from several tools doesn't show
    recipients the same choice twice. `saved_matches` holds the matches
    earlier imports from the same tool saved, so a matched category renamed later is still found. One deleted later
    isn't: the run falls back to the name, then creates the imported category.
    """
    by_key = {category.key: category for category in categories}
    all_keys = set(by_key)
    from_saved = _saved_matches(team_id, by_key, saved_matches or {})
    by_key = {key: category for key, category in by_key.items() if key not in from_saved}
    existing = set(MessageCategory.objects.filter(team_id=team_id, key__in=list(by_key)).values_list("key", flat=True))
    missing = {key: category for key, category in by_key.items() if key not in existing}
    matched = _matched_by_name(team_id, missing, saved_matches or {})
    new_rows: list[MessageCategory] = []
    if len(matched) < len(missing):
        with transaction.atomic():
            # Two tools importing at once would each create a category the other is about to create.
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", [f"message-category-import:{team_id}"]
                )
            # A writer that doesn't take the lock can add one of these keys after the read above.
            taken = set(
                MessageCategory.objects.filter(team_id=team_id, key__in=list(missing)).values_list("key", flat=True)
            )
            by_name = _live_marketing_categories_by_name(team_id)
            claimed = set((saved_matches or {}).values())
            matched = {}
            for key, category in sorted(missing.items()):
                if key in taken:
                    continue
                if category_id := _name_match(by_name, category, claimed):
                    matched[key] = category_id
                    continue
                new_rows.append(
                    MessageCategory(
                        team_id=team_id,
                        key=key,
                        name=category.name,
                        description=category.description,
                        public_description=category.description
                        if category.public_description is None
                        else category.public_description,
                        category_type=MessageCategoryType.MARKETING,
                        created_by_id=created_by_id,
                    )
                )
            MessageCategory.objects.bulk_create(new_rows, ignore_conflicts=True)
    live = MessageCategory.objects.filter(team_id=team_id, key__in=list(by_key), deleted=False)
    ids = {key: str(category_id) for key, category_id in live.values_list("key", "id")}
    matched |= from_saved
    created = sum(1 for row in new_rows if ids.get(row.key) == str(row.id))
    return CategoryImportResult(
        ids_by_key={**ids, **matched},
        created=created,
        matched=len(matched),
        already_present=len(all_keys) - created - len(matched),
        matches=matched,
    )


def taken_template_keys(team_id: int, keys: list[str]) -> set[str]:
    """Keys an import leaves alone. A deleted template counts too: importing again must not bring it back."""
    rows = MessageTemplate.objects.filter(team_id=team_id, key__in=keys).values_list("key", flat=True)
    return {key for key in rows if key} | code_email_keys(team_id, keys)


def code_email_keys(team_id: int, keys: Iterable[str]) -> set[str]:
    """Keys a code email already sends under. An imported template with one of them would take over those sends."""
    return set(
        TransactionalEmailKey.objects.for_team(team_id, canonical=True)
        .filter(key__in=list(keys))
        .values_list("key", flat=True)
    )
