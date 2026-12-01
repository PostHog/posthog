from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("aeo", "0029_check_billed_searches"),
    ]

    operations = [
        migrations.AddField(
            model_name="aeocitationcheck",
            name="mention_place",
            field=models.SmallIntegerField(
                blank=True,
                help_text="1 plus the competitors the answer names before its first own brand, from the catalog its brand rows were last resolved against. Null when the answer names no own brand, and until the brand rows are resolved.",
                null=True,
            ),
        ),
    ]
