import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("autoresearch", "0009_iteration_baseline"),
    ]

    operations = [
        migrations.AddField(
            model_name="autoresearchtrainingrun",
            name="verdict",
            field=models.CharField(
                blank=True,
                choices=[
                    ("continue", "Continue"),
                    ("refresh_only", "Refresh only"),
                    ("wait_for_outcomes", "Wait for outcomes"),
                    ("needs_attention", "Needs attention"),
                ],
                max_length=20,
                null=True,
            ),
        ),
        migrations.AddField(
            model_name="autoresearchtrainingrun",
            name="verdict_reason",
            field=models.TextField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="autoresearchtrainingrun",
            name="verdict_next_run_in_days",
            field=models.PositiveSmallIntegerField(
                blank=True, null=True, validators=[django.core.validators.MinValueValidator(1)]
            ),
        ),
    ]
