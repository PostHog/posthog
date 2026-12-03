from urllib.parse import urlsplit

from django.db import migrations

_BATCH_SIZE = 500
_NAME_MAX_LENGTH = 200


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


def _rename_url_named_rows(model, name_field: str) -> None:
    last_id = None
    while True:
        page = model.objects.order_by("id").only("id", name_field, "url")
        if last_id is not None:
            page = page.filter(id__gt=last_id)
        rows = list(page[:_BATCH_SIZE])
        if not rows:
            return
        last_id = rows[-1].id
        renamed = []
        for row in rows:
            origin = _origin(row.url)[:_NAME_MAX_LENGTH]
            name = getattr(row, name_field)
            if name == row.url[:_NAME_MAX_LENGTH] and name != origin:
                setattr(row, name_field, origin)
                renamed.append(row)
        model.objects.bulk_update(renamed, [name_field])


def name_url_named_servers_by_origin(apps, schema_editor):
    """Rename registrations and installations whose name is their URL to the URL's origin.

    Unnamed ones used to take their full URL as the name, and every member sees the name, so a secret in the URL's
    userinfo, path or query reached members who may only see the origin.
    """
    _rename_url_named_rows(apps.get_model("mcp_store", "MCPGatewayServer"), "name")
    _rename_url_named_rows(apps.get_model("mcp_store", "MCPServerInstallation"), "display_name")


class Migration(migrations.Migration):
    dependencies = [
        ("mcp_store", "0036_installation_url_hidden_from_owner"),
    ]

    operations = [
        migrations.RunPython(name_url_named_servers_by_origin, migrations.RunPython.noop, elidable=True),
    ]
