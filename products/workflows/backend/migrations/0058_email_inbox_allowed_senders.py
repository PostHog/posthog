import django.contrib.postgres.fields
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("workflows", "0057_received_email_inbox_id_idx")]

    operations = [
        migrations.AddField(
            model_name="emailinbox",
            name="allowed_senders",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.CharField(max_length=320), blank=True, db_default=[], default=list, size=None
            ),
        ),
    ]
