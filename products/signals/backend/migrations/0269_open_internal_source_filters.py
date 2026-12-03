from django.db import migrations

# The sources that were open to every organization through a feature flag on their `internal` rollout
# state. Frozen here, because what an applied migration did must not change when the seeds do.
SOURCES = (("linear", "issue"), ("github", "issue"))


def open_internal_sources(apps, schema_editor):
    SignalFilterSourceDefinition = apps.get_model("signals", "SignalFilterSourceDefinition")
    for source_product, source_type in SOURCES:
        SignalFilterSourceDefinition._default_manager.filter(
            source_product=source_product, source_type=source_type, rollout_state="internal"
        ).update(rollout_state="enabled")


class Migration(migrations.Migration):
    dependencies = [
        ("signals", "0268_signalteamconfig_auto_close_inactive_reports_after_days"),
    ]

    operations = [
        # Reverse is a noop: the previous code opens `enabled` to every organization, as it opened these
        # sources through the flag, and a reverse cannot tell the rows this migration moved from rows that
        # were already `enabled`.
        migrations.RunPython(open_internal_sources, migrations.RunPython.noop, elidable=True),
    ]
