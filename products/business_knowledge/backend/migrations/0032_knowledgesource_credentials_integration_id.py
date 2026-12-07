from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("business_knowledge", "0031_learned_sources_join_several_libraries"),
    ]

    operations = [
        migrations.AddField(
            model_name="knowledgesource",
            name="credentials_integration_id",
            field=models.CharField(blank=True, max_length=64, null=True),
        ),
    ]
