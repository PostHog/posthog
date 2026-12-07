from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("replay_vision", "0158_backfill_replayscanner_scope"),
    ]

    operations = [
        # State only: the table stays until a later migration drops it, after this release is on every pod.
        # Neither of its foreign keys has a database constraint, so no parent delete can fail on a row left here.
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.DeleteModel(name="ReplayObservationAnchorSimilarity"),
            ],
        ),
    ]
