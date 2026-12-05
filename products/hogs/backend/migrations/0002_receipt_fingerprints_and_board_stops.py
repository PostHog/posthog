from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("hogs", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="boardrun",
            name="cancel_requested_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="commandreceipt",
            name="fingerprint",
            field=models.CharField(max_length=64, null=True),
        ),
    ]
