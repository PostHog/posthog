from django.db import migrations, models

from posthog.migration_helpers import CreateIndexConcurrently


class Migration(migrations.Migration):
    atomic = False

    dependencies = [("ai_observability", "0095_experiment_score_history_index")]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                CreateIndexConcurrently(
                    index_name="uniq_live_clustering_job_name",
                    table_name="llm_analytics_clusteringjob",
                    columns="(team_id, name)",
                    unique=True,
                    where="WHERE analysis_level <> 'evaluation'",
                ),
            ],
            state_operations=[
                migrations.AddConstraint(
                    model_name="clusteringjob",
                    constraint=models.UniqueConstraint(
                        fields=("team", "name"),
                        condition=~models.Q(analysis_level="evaluation"),
                        name="uniq_live_clustering_job_name",
                    ),
                ),
            ],
        ),
    ]
