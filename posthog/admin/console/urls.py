from django.contrib import admin
from django.urls import URLPattern, path, re_path

from posthog.admin.console import views
from posthog.admin.console.moved import MovedAction, MovedToConsole
from posthog.admin.console.records import RECORD_TYPES, RELATED_SEGMENT, TOOLS_SEGMENT, RecordType
from posthog.admin.console.registry import ConsoleRegistry, console


def moved_url_patterns(registry: ConsoleRegistry = console) -> list[URLPattern]:
    # Panels, tools and their console.py modules declare the old Django admin URLs they replaced, so a product
    # moves its own URLs without editing this file.
    patterns = []
    for moved in registry.moved():
        if isinstance(moved, MovedAction):
            view = MovedToConsole.record_redirect(RECORD_TYPES[moved.record].plural, moved.target, moved.resolver)
            patterns.append(path(moved.old_path, view))
        else:
            patterns.append(path(moved.old_path, MovedToConsole.page_redirect(moved.title, moved.url, moved.note)))
    return patterns


def tool_routes(prefix: str, record_type: RecordType | None) -> list[URLPattern]:
    """The routes of a tool page and its parts. A tool about one record has them under the record's URL as well."""
    name = record_type.tool_url_name if record_type is not None else "admin_console_tool"
    extra = {"record": record_type.key} if record_type is not None else {}
    return [
        path(f"{prefix}<slug:tool_key>/", admin.site.admin_view(views.tool_page), extra, name=name),
        path(
            f"{prefix}<slug:tool_key>/live/<slug:live_key>/",
            admin.site.admin_view(views.tool_live),
            extra,
            name=f"{name}_live",
        ),
        path(
            f"{prefix}<slug:tool_key>/download/<slug:download_key>/",
            admin.site.admin_view(views.tool_download),
            extra,
            name=f"{name}_download",
        ),
        path(
            f"{prefix}<slug:tool_key>/<slug:operation_key>/",
            admin.site.admin_view(views.run_tool_operation),
            extra,
            name=f"{name}_operation",
        ),
    ]


# Every route sits under /admin/, so AdminOAuth2Middleware adds its Google step-up, and admin_view
# adds the staff check, the login redirect and CSRF protection. The console needs no auth of its own.
urlpatterns = [
    path("admin/console/", admin.site.admin_view(views.console_home), name="admin_console_home"),
    # Old lists of teams. Before the record routes, which would read "teams" as a relation that does not exist.
    path(
        f"admin/console/organizations/<uuid:pk>/{RELATED_SEGMENT}/teams/",
        admin.site.admin_view(views.relation_moved),
        {"record": "organization", "relation_key": "projects"},
    ),
    path(
        f"admin/console/projects/<int:pk>/{RELATED_SEGMENT}/teams/",
        admin.site.admin_view(views.relation_moved),
        {"record": "team", "relation_key": "environments"},
    ),
    path(
        f"admin/console/projects/<int:pk>/{RELATED_SEGMENT}/project/",
        admin.site.admin_view(views.relation_moved),
        {"record": "team", "relation_key": None},
    ),
    *[
        route
        for record_type in RECORD_TYPES.values()
        for route in (
            path(
                f"admin/console/{record_type.plural}/",
                admin.site.admin_view(views.record_list),
                {"record": record_type.key},
                name=f"{record_type.url_name}_list",
            ),
            path(
                f"admin/console/{record_type.plural}/<{record_type.pk_converter}:pk>/<slug:section>/",
                admin.site.admin_view(views.record_section),
                {"record": record_type.key},
                name=f"{record_type.url_name}_section",
            ),
            path(
                f"admin/console/{record_type.plural}/<{record_type.pk_converter}:pk>/",
                admin.site.admin_view(views.record_detail),
                {"record": record_type.key},
                name=record_type.url_name,
            ),
            # Before the operation route, which would read "related" as a panel key. The registry refuses a panel
            # with that key.
            path(
                f"admin/console/{record_type.plural}/<{record_type.pk_converter}:pk>/{RELATED_SEGMENT}/<slug:relation_key>/",
                admin.site.admin_view(views.related_list),
                {"record": record_type.key},
                name=record_type.related_url_name,
            ),
            # Also before the operation route, which would read "tools" as a panel key. The registry refuses a panel
            # with that key.
            *tool_routes(
                f"admin/console/{record_type.plural}/<{record_type.pk_converter}:pk>/{TOOLS_SEGMENT}/", record_type
            ),
            path(
                f"admin/console/{record_type.plural}/<{record_type.pk_converter}:pk>/<slug:panel_key>/<slug:operation_key>/",
                admin.site.admin_view(views.run_operation),
                {"record": record_type.key},
                name=record_type.operation_url_name,
            ),
        )
    ],
    path("admin/console/tools/", admin.site.admin_view(views.tools_index), name="admin_console_tools"),
    *tool_routes("admin/console/tools/", None),
    path("admin/console/results/", admin.site.admin_view(views.results_index), name="admin_console_results"),
    path(
        "admin/console/results/<slug:result_id>/",
        admin.site.admin_view(views.operation_result),
        name="admin_console_result",
    ),
    *moved_url_patterns(),
    re_path(r"^admin/console/teams/(?P<rest>.*)$", admin.site.admin_view(views.teams_moved)),
    # APPEND_SLASH is off, so a console URL typed without its trailing slash would fall through to the
    # Django admin catch-all.
    re_path(
        r"^admin/console(?P<rest>(?:/.*[^/])?)$",
        admin.site.admin_view(views.append_slash),
        name="admin_console_append_slash",
    ),
]
