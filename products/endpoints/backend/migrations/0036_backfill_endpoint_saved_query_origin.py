from django.db import migrations


def mark_endpoint_saved_queries(apps, schema_editor):
    EndpointVersion = apps.get_model("endpoints", "EndpointVersion")
    SavedQuery = apps.get_model("data_modeling", "DataWarehouseSavedQuery")
    saved_query_ids = EndpointVersion.objects.exclude(saved_query_id=None).values_list("saved_query_id", flat=True)
    SavedQuery.objects.filter(id__in=saved_query_ids).exclude(origin="managed_viewset").update(origin="endpoint")


class Migration(migrations.Migration):
    dependencies = [
        ("data_warehouse", "0008_backfill_saved_query_origin"),
        ("endpoints", "0035_endpoint_cache_ttl"),
    ]

    operations = [migrations.RunPython(mark_endpoint_saved_queries, migrations.RunPython.noop)]
