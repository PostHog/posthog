from urllib.parse import urlsplit

from django.db import migrations

_BATCH_SIZE = 500
_NAME_MAX_LENGTH = 200


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}"


def name_url_named_servers_by_origin(apps, schema_editor):
    """Rename registrations whose name is their URL to the URL's origin.

    Unnamed registrations used to take their full URL as the name, and every member sees the name, so a secret in
    the URL's userinfo, path or query reached members who may only see the origin.
    """
    MCPGatewayServer = apps.get_model("mcp_store", "MCPGatewayServer")

    last_id = None
    while True:
        page = MCPGatewayServer.objects.order_by("id").only("id", "name", "url")
        if last_id is not None:
            page = page.filter(id__gt=last_id)
        servers = list(page[:_BATCH_SIZE])
        if not servers:
            return
        last_id = servers[-1].id
        renamed = []
        for server in servers:
            origin = _origin(server.url)[:_NAME_MAX_LENGTH]
            if server.name == server.url[:_NAME_MAX_LENGTH] and server.name != origin:
                server.name = origin
                renamed.append(server)
        MCPGatewayServer.objects.bulk_update(renamed, ["name"])


class Migration(migrations.Migration):
    dependencies = [
        ("mcp_store", "0036_installation_url_hidden_from_owner"),
    ]

    operations = [
        migrations.RunPython(name_url_named_servers_by_origin, migrations.RunPython.noop, elidable=True),
    ]
