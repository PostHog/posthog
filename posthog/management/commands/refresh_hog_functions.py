import json
import time
from typing import Any

from django.core.management.base import BaseCommand
from django.core.paginator import Paginator

import structlog

from posthog.hogql.compiler.bytecode_signing import count_unsigned_programs, sign_bytecode

from posthog.dataclasses import frozen

from products.cdp.backend.filters import DATA_WAREHOUSE_SOURCES, RUNTIME_CONTRACT, compile_filters_bytecode
from products.cdp.backend.models.hog_function_template import HogFunctionTemplate
from products.cdp.backend.models.hog_functions.hog_function import (
    SIGNED_JSON_FIELDS,
    TYPES_WITH_JAVASCRIPT_SOURCE,
    HogFunction,
    HogFunctionType,
)
from products.cdp.backend.validation import compile_hog, generate_template_bytecode

logger = structlog.get_logger(__name__)


@frozen
class Refresh:
    stamped: int
    skipped: int
    # Skipped items whose stamp from this runtime was removed.
    unstamped: int


def _compilable_value(value: Any, item_type: str | None) -> Any:
    """The part of a stored value the save path compiles.

    An email input carries the visual editor's design beside the body, and the save path leaves it
    out. Compiling it here would fail on designs the template parser refuses, and the input would
    lose its stamp for a reason the save path never had.
    """
    if item_type in ("email", "native_email") and isinstance(value, dict):
        return {key: value[key] for key in value if key != "design"}
    return value


def _item_types(inputs_schema: object) -> dict[str, str | None]:
    if not isinstance(inputs_schema, list):
        return {}
    return {
        entry["key"]: entry.get("type")
        for entry in inputs_schema
        if isinstance(entry, dict) and isinstance(entry.get("key"), str)
    }


def _mappings(hog_function: HogFunction) -> list[dict[str, Any]]:
    return [mapping for mapping in (hog_function.mappings or []) if isinstance(mapping, dict)]


def _drop_current_stamp(item: dict[str, Any]) -> bool:
    """
    Remove a stamp from this runtime from bytecode that today's guard refuses.

    The runtime is unchanged, so the guard is what changed, and the compiler accepted a template it
    should not have. Keeping the stamp would class the owner's broken template as our bug. A stamp
    from an older runtime stays: the refusal can come from a runtime change, which is our drift.
    """
    if item.get("bytecode_contract") != RUNTIME_CONTRACT:
        return False
    del item["bytecode_contract"]
    return True


def _refresh_store(
    hog_function: HogFunction,
    store: dict[str, Any],
    item_types: dict[str, str | None],
    is_dwh_source: bool,
    mapping_index: int | None,
) -> Refresh:
    stamped = 0
    skipped = 0
    unstamped = 0
    for key, item in store.items():
        if not isinstance(item, dict) or item.get("templating", "hog") != "hog" or "bytecode" not in item:
            continue
        try:
            bytecode = generate_template_bytecode(
                _compilable_value(item.get("value"), item_types.get(key)),
                set(),
                function_type=hog_function.type,
                is_dwh_source=is_dwh_source,
                validate_globals=True,
            )
        except Exception as e:
            skipped += 1
            if _drop_current_stamp(item):
                unstamped += 1
            logger.warning(
                "hog_function_input_template_no_longer_compiles",
                hog_function_id=str(hog_function.id),
                team_id=hog_function.team_id,
                mapping_index=mapping_index,
                input_key=key,
                error=str(e),
            )
            continue
        # The compiler returns opcode enums; the stored form is plain JSON, like a save writes it.
        item["bytecode"] = json.loads(json.dumps(bytecode))
        item["bytecode_contract"] = RUNTIME_CONTRACT
        # The JSON copy is no longer marked as compiled here, so the save would not sign it. This
        # command compiled it, so it signs it.
        _set_signature(hog_function.team_id, item)
        stamped += 1
    return Refresh(stamped=stamped, skipped=skipped, unstamped=unstamped)


def _set_signature(team_id: int, item: dict[str, Any]) -> None:
    try:
        signature = sign_bytecode(team_id, item["bytecode"])
    except ValueError:
        # A signature of the bytecode this compile replaced would read as tampered, not as unsigned.
        item.pop("bytecode_sig", None)
        return
    # Without a key nothing is checked either, so a stored signature stays.
    if signature:
        item["bytecode_sig"] = signature


def refresh_code(hog_function: HogFunction) -> Refresh:
    """
    Recompile the function's code and its masking hash expression, the way a save through the API
    does. The model's save compiles neither. Code that no longer compiles keeps its stored bytecode,
    which then has no valid signature and is reported.
    """
    stamped = 0
    skipped = 0
    if hog_function.type not in TYPES_WITH_JAVASCRIPT_SOURCE and hog_function.hog and hog_function.bytecode is not None:
        try:
            hog_function.bytecode = compile_hog(hog_function.hog, hog_function.type or "destination")
            stamped += 1
        except Exception as e:
            skipped += 1
            logger.warning(
                "hog_function_code_no_longer_compiles",
                hog_function_id=str(hog_function.id),
                team_id=hog_function.team_id,
                error=str(e),
            )
    masking = hog_function.masking
    if isinstance(masking, dict) and isinstance(masking.get("hash"), str):
        try:
            masking["bytecode"] = generate_template_bytecode(masking["hash"], input_collector=set())
            stamped += 1
        except Exception as e:
            skipped += 1
            logger.warning(
                "hog_function_masking_no_longer_compiles",
                hog_function_id=str(hog_function.id),
                team_id=hog_function.team_id,
                error=str(e),
            )
    return Refresh(stamped=stamped, skipped=skipped, unstamped=0)


def unsigned_programs(hog_function: HogFunction) -> int:
    """How many stored `bytecode` values with a program in them carry no valid signature."""
    return count_unsigned_programs(
        hog_function.team_id,
        [
            {"bytecode": hog_function.bytecode, "bytecode_sig": hog_function.bytecode_sig},
            *(getattr(hog_function, field) for field in SIGNED_JSON_FIELDS),
        ],
    )


def refresh_input_templates(hog_function: HogFunction) -> Refresh:
    """
    Recompile every hog input template from its stored value, the way a save through the API does,
    and stamp it with the runtime it was checked against. The model's save only recompiles filters.
    This includes the inputs of each mapping, which the runtime merges into the invocation.

    An input the current guard refuses keeps its stored bytecode and loses a stamp from this runtime:
    it fails at run time exactly as before, and an unstamped failure is classified as the owner's.
    """
    is_dwh_source = (hog_function.filters or {}).get("source") in DATA_WAREHOUSE_SOURCES
    item_types = _item_types(hog_function.inputs_schema)
    results: list[Refresh] = []
    for store_name in ("inputs", "encrypted_inputs"):
        store: dict[str, Any] = getattr(hog_function, store_name) or {}
        result = _refresh_store(hog_function, store, item_types, is_dwh_source, mapping_index=None)
        if result.stamped or result.unstamped:
            setattr(hog_function, store_name, store)
        results.append(result)
    for index, mapping in enumerate(_mappings(hog_function)):
        if isinstance(mapping.get("inputs"), dict):
            results.append(
                _refresh_store(
                    hog_function,
                    mapping["inputs"],
                    _item_types(mapping.get("inputs_schema")),
                    is_dwh_source,
                    mapping_index=index,
                )
            )
    return Refresh(
        stamped=sum(r.stamped for r in results),
        skipped=sum(r.skipped for r in results),
        unstamped=sum(r.unstamped for r in results),
    )


def refresh_mapping_filters(hog_function: HogFunction) -> Refresh:
    """
    Recompile the filters of each mapping, the way a save through the API does. The model's save only
    recompiles the top-level filters, and on a mapped destination the event filters live in the mappings.

    Filters that no longer compile keep their stored bytecode and lose a stamp from this runtime, the
    same as inputs.
    """
    stamped = 0
    skipped = 0
    unstamped = 0
    for index, mapping in enumerate(_mappings(hog_function)):
        filters = mapping.get("filters")
        if not isinstance(filters, dict) or "bytecode" not in filters:
            continue
        # compile_filters_bytecode nulls the bytecode on error, so it gets a copy.
        compiled = compile_filters_bytecode({**filters}, hog_function.team)
        if compiled.get("bytecode_error"):
            skipped += 1
            if _drop_current_stamp(filters):
                unstamped += 1
            logger.warning(
                "hog_function_mapping_filters_no_longer_compile",
                hog_function_id=str(hog_function.id),
                team_id=hog_function.team_id,
                mapping_index=index,
                error=compiled["bytecode_error"],
            )
            continue
        mapping["filters"] = compiled
        stamped += 1
    return Refresh(stamped=stamped, skipped=skipped, unstamped=unstamped)


def filters_error(hog_function: HogFunction) -> str | None:
    """Why the top-level filters do not compile, without writing anything. None when they do."""
    return compile_filters_bytecode({**(hog_function.filters or {})}, hog_function.team).get("bytecode_error")


# Every type whose bytecode the CDP services run. Site functions run transpiled JavaScript in the browser.
EXECUTED_TYPES = [t for t in HogFunctionType.values if t not in TYPES_WITH_JAVASCRIPT_SOURCE]


class Command(BaseCommand):
    help = (
        "Refresh HogFunctions (both enabled and disabled) by re-saving them, which recompiles their "
        "code, masking, filters, hog input templates and mappings, stamps them with the current runtime contract "
        "and signs their bytecode"
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--team-id", type=int, help="Team ID to refresh HogFunctions for (if not provided, processes all teams)"
        )
        parser.add_argument(
            "--hog-function-id",
            type=str,
            help="Specific HogFunction ID to refresh (if provided, only this function is processed)",
        )
        parser.add_argument(
            "--type",
            action="append",
            choices=EXECUTED_TYPES,
            help="Function type to refresh. Repeatable. Defaults to destination.",
        )
        parser.add_argument(
            "--templates",
            action="store_true",
            help="Also re-save every function template, which recompiles and signs the code workflow steps run.",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Recompile and report what would be stamped or skipped, without saving anything.",
        )

    def handle(self, *args, **options):
        start_time = time.time()
        total_processed = 0
        total_updated = 0
        error_count = 0
        inputs_stamped = 0
        inputs_skipped = 0
        inputs_unstamped = 0
        filters_stamped = 0
        filters_skipped = 0
        mapping_filters_stamped = 0
        mapping_filters_skipped = 0
        mapping_filters_unstamped = 0
        code_stamped = 0
        code_skipped = 0
        unsigned = 0

        team_id = options.get("team_id")
        hog_function_id = options.get("hog_function_id")
        types = options.get("type") or ["destination"]
        dry_run: bool = options.get("dry_run", False)
        page_size = 1000

        self.stdout.write("Starting HogFunction refresh..." + (" (dry run, nothing is saved)" if dry_run else ""))

        if options.get("templates"):
            self.refresh_templates(dry_run)

        queryset = HogFunction.objects.filter(deleted=False, type__in=types).select_related("team")

        if hog_function_id:
            queryset = queryset.filter(id=hog_function_id)
            self.stdout.write(f"Processing single HogFunction: {hog_function_id}")
        elif team_id:
            queryset = queryset.filter(team_id=team_id)
            self.stdout.write(f"Processing HogFunctions for team: {team_id}")
        else:
            self.stdout.write("Processing HogFunctions for all teams")

        total_count = queryset.count()
        self.stdout.write(f"Found {total_count} HogFunctions to process (includes both enabled and disabled functions)")

        if total_count == 0:
            self.stdout.write(self.style.WARNING("No HogFunctions found matching criteria"))
            return

        paginator = Paginator(queryset.order_by("id"), page_size)

        for page_num in paginator.page_range:
            page = paginator.page(page_num)

            self.stdout.write(
                f"Processing page {page_num}/{paginator.num_pages} ({len(page.object_list)} functions)..."
            )

            for hog_function in page.object_list:
                try:
                    total_processed += 1
                    refreshed_code = refresh_code(hog_function)
                    refreshed = refresh_input_templates(hog_function)
                    refreshed_mapping_filters = refresh_mapping_filters(hog_function)
                    if dry_run:
                        error = filters_error(hog_function)
                    else:
                        hog_function.save()
                        total_updated += 1
                        # The save leaves the error beside filters that no longer compile, and keeps their bytecode.
                        error = (hog_function.filters or {}).get("bytecode_error")
                    # Counted after the save, so the summary reports what reached the database.
                    if error:
                        filters_skipped += 1
                        # A destination whose filters do not compile fails on every event, so the run
                        # names it rather than only counting it. Turning it off is the owner's call.
                        self.stdout.write(
                            self.style.WARNING(
                                f"Filters do not compile: team {hog_function.team_id}, "
                                f"function {hog_function.id} ({hog_function.name!r}): {error!r}"
                            )
                        )
                        logger.warning(
                            "hog_function_filters_no_longer_compile",
                            hog_function_id=str(hog_function.id),
                            team_id=hog_function.team_id,
                            error=error,
                        )
                    else:
                        filters_stamped += 1
                    code_stamped += refreshed_code.stamped
                    code_skipped += refreshed_code.skipped
                    if not dry_run:
                        # A program left unsigned stops running once the CDP services enforce signatures.
                        function_unsigned = unsigned_programs(hog_function)
                        if function_unsigned:
                            unsigned += 1
                            self.stdout.write(
                                self.style.WARNING(
                                    f"Unsigned bytecode left: team {hog_function.team_id}, "
                                    f"function {hog_function.id} ({hog_function.name!r}): {function_unsigned} value(s)"
                                )
                            )
                    inputs_stamped += refreshed.stamped
                    inputs_skipped += refreshed.skipped
                    inputs_unstamped += refreshed.unstamped
                    mapping_filters_stamped += refreshed_mapping_filters.stamped
                    mapping_filters_skipped += refreshed_mapping_filters.skipped
                    mapping_filters_unstamped += refreshed_mapping_filters.unstamped
                except Exception as e:
                    error_count += 1
                    logger.error(
                        "Error refreshing HogFunction",
                        hog_function_id=hog_function.id,
                        error=str(e),
                        exc_info=True,
                    )

        # Output summary
        duration = time.time() - start_time
        self.stdout.write(
            self.style.SUCCESS(
                f"{'Dry run' if dry_run else 'Refresh'} completed in {duration:.2f}s. "
                f"Processed: {total_processed}, "
                f"Updated: {total_updated}, "
                f"Code stamped: {code_stamped}, "
                f"Code skipped: {code_skipped}, "
                f"Functions with unsigned bytecode: {unsigned}, "
                f"Filters stamped: {filters_stamped}, "
                f"Filters skipped: {filters_skipped}, "
                f"Inputs stamped: {inputs_stamped}, "
                f"Inputs skipped: {inputs_skipped}, "
                f"Inputs unstamped: {inputs_unstamped}, "
                f"Mapping filters stamped: {mapping_filters_stamped}, "
                f"Mapping filters skipped: {mapping_filters_skipped}, "
                f"Mapping filters unstamped: {mapping_filters_unstamped}, "
                f"Errors: {error_count}"
            )
        )

    def refresh_templates(self, dry_run: bool) -> None:
        signed = 0
        unsigned = 0
        for template in HogFunctionTemplate.objects.order_by("id").iterator(chunk_size=500):
            if dry_run or template.code_language != "hog":
                continue
            template.compile_and_sign_bytecode()
            if template.bytecode is not None:
                # Not save(): it recomputes the sha, and older versions of a template would then
                # collide with the current one. Functions keep pointing at the sha they were made from.
                HogFunctionTemplate.objects.filter(pk=template.pk).update(
                    bytecode=template.bytecode, bytecode_sig=template.bytecode_sig
                )
                signed += 1
            else:
                unsigned += 1
                self.stdout.write(
                    self.style.WARNING(f"Template bytecode left unsigned: {template.template_id} ({template.sha})")
                )
        self.stdout.write(f"Templates signed: {signed}, templates left unsigned: {unsigned}")
