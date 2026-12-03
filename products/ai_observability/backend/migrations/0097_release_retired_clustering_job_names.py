from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("ai_observability", "0096_clustering_job_live_name_uniqueness")]

    operations = [
        migrations.RemoveConstraint(
            model_name="clusteringjob",
            name="unique_clustering_job_name_per_team",
        ),
    ]
