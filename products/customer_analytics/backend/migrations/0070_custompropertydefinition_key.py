from django.db import migrations, models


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
    ]
