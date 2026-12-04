import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("ai_observability", "0096_generation_trend_pilot")]

    operations = [
        migrations.AddField(
            model_name=model,
            name="team",
            field=models.ForeignKey(
                "posthog.Team",
                on_delete=django.db.models.deletion.CASCADE,
                null=True,
                db_constraint=False,
                related_name="+",
            ),
        )
        for model in ("generationtrend", "generationtrendday")
    ]
