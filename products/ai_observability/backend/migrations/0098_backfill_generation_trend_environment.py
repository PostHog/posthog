from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.models import OuterRef, Subquery


def populate_team_from_job(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    database = schema_editor.connection.alias
    jobs = apps.get_model("ai_observability", "ClusteringJob").objects.using(database)
    team_id = Subquery(jobs.filter(pk=OuterRef("job_id")).values("team_id")[:1])
    for model in ("GenerationTrend", "GenerationTrendDay"):
        rows = apps.get_model("ai_observability", model).objects.using(database)
        rows.filter(team_id__isnull=True).update(team_id=team_id)


class Migration(migrations.Migration):
    dependencies = [("ai_observability", "0097_generation_trend_environment")]

    operations = [migrations.RunPython(populate_team_from_job, reverse_code=migrations.RunPython.noop)]
