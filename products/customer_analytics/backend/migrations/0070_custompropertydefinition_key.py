import re
import unicodedata

from django.db import migrations, models


def _create_key(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    key = re.sub(r"[^a-z0-9]+", "_", ascii_name.lower()).strip("_") or "property"
    if key[0].isdigit():
        key = f"_{key}"
    return key[:390]


def backfill_custom_property_definition_keys(apps, schema_editor):
    CustomPropertyDefinition = apps.get_model("customer_analytics", "CustomPropertyDefinition")
    definitions = CustomPropertyDefinition.objects.using(schema_editor.connection.alias)
    taken = set(definitions.filter(key__isnull=False).values_list("team_id", "key"))
    pending = list(definitions.filter(key__isnull=True).order_by("team_id", "created_at", "id"))
    for definition in pending:
        base = _create_key(definition.name)
        key, suffix = base, 2
        # Names that differ only in case or punctuation snake-case to the same key, and keys are unique per team.
        while (definition.team_id, key) in taken:
            key, suffix = f"{base}_{suffix}", suffix + 1
        taken.add((definition.team_id, key))
        definition.key = key
    definitions.bulk_update(pending, ["key"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [
        ("customer_analytics", "0069_custompropertysource_missing_row_behavior"),
    ]

    operations = [
        migrations.AddField(
            model_name="custompropertydefinition",
            name="key",
            field=models.CharField(
                help_text="Snake-cased name, set once on create. SQL queries reference the property by it, so renames keep it.",
                max_length=400,
                null=True,
            ),
        ),
        migrations.RunPython(backfill_custom_property_definition_keys, migrations.RunPython.noop),
    ]
