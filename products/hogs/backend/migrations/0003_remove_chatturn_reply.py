from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("hogs", "0002_receipt_fingerprints_and_board_stops"),
    ]

    operations = [
        migrations.RemoveField(model_name="chatturn", name="reply"),
    ]
