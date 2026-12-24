from typing import Any

from django.db import migrations

# TikTok ids go above 2**53, and a JSON reader that parses numbers as doubles rounds them. Store
# them as strings. The rule is copied from `posthog.models.integration.tiktok_ads` so that a later
# change there does not change this migration.
MAX_SAFE_JSON_INTEGER = 2**53 - 1
ID_LIST_CONFIG_KEYS = ("advertiser_ids",)
BATCH_SIZE = 100


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def unsafe_ints_as_strings(value: Any) -> Any:
    if _is_int(value) and abs(value) > MAX_SAFE_JSON_INTEGER:
        return str(value)
    if isinstance(value, list):
        return [unsafe_ints_as_strings(item) for item in value]
    if isinstance(value, dict):
        return {key: unsafe_ints_as_strings(item) for key, item in value.items()}
    return value


def config_with_string_ids(config: Any) -> Any:
    result = unsafe_ints_as_strings(config)
    if isinstance(result, dict):
        for key in ID_LIST_CONFIG_KEYS:
            ids = result.get(key)
            if isinstance(ids, list):
                result[key] = [str(item) if _is_int(item) else item for item in ids]
    return result


def store_tiktok_ads_ids_as_strings(apps, schema_editor) -> None:
    Integration = apps.get_model("posthog", "Integration")
    # bin/migrate runs on `default_direct`, and only that alias has the migration transaction that
    # select_for_update needs. The router would send the queries to `default`.
    db_alias = schema_editor.connection.alias
    last_id = 0
    while True:
        # Page by id. The migration transaction holds the row locks; the table has few rows of this kind.
        rows = list(
            Integration.objects.using(db_alias)
            .select_for_update()
            .filter(kind="tiktok-ads", id__gt=last_id)
            .order_by("id")
            .only("id", "config", "sensitive_config")[:BATCH_SIZE]
        )
        if not rows:
            return
        for row in rows:
            changes: dict[str, Any] = {}
            config = config_with_string_ids(row.config)
            if config != row.config:
                changes["config"] = config
            # Ciphertext that could not be decrypted reads as a string, so it is never rewritten.
            sensitive_config = unsafe_ints_as_strings(row.sensitive_config)
            if sensitive_config != row.sensitive_config:
                changes["sensitive_config"] = sensitive_config
            if changes:
                # The row_version trigger bumps the version, so the mirror sees the new content.
                Integration.objects.using(db_alias).filter(id=row.id).update(**changes)
        last_id = rows[-1].id


class Migration(migrations.Migration):
    dependencies = [("posthog", "1467_drop_team_secret_token_unique_indexes")]

    operations = [
        migrations.RunPython(store_tiktok_ads_ids_as_strings, migrations.RunPython.noop, elidable=True),
    ]
