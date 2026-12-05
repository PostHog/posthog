from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("error_tracking", "0058_errortrackingissue_resolved_at_latest_release")]

    operations = [
        migrations.AddField(
            model_name="errortrackingissuetagrule",
            name="kind",
            field=models.CharField(
                choices=[("property", "Property"), ("decision_model", "Decision model")],
                db_default="property",
                default="property",
                max_length=32,
            ),
        ),
        migrations.AddField(
            model_name="errortrackingissuetagrule",
            name="question",
            field=models.TextField(blank=True, db_default="", default=""),
        ),
    ]
