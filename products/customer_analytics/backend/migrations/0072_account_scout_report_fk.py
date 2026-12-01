from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("customer_analytics", "0071_account_scout_report_id_index"),
        ("signals", "0267_signalscoutconfig_max_messages_per_day"),
    ]

    operations = [
        migrations.RunSQL(
            sql="""
                ALTER TABLE customer_analytics_accountscoutreportlink
                ADD CONSTRAINT ca_scout_report_id_fk
                FOREIGN KEY (report_id) REFERENCES signals_signalreport (id)
                ON DELETE CASCADE NOT VALID;
            """,
            reverse_sql="""
                ALTER TABLE customer_analytics_accountscoutreportlink
                DROP CONSTRAINT ca_scout_report_id_fk;
            """,
        ),
    ]
