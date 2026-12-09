from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("posthog", "1471_seal_replay_reverse_accessors")]

    operations = [
        migrations.AddField(
            model_name="tag",
            name="is_verified",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
