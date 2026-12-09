# Test cases for no-stock-csv-renderer rule
# ruff: noqa: F401, F811

from rest_framework.settings import api_settings
from rest_framework_csv import renderers as csvrenderers
from rest_framework_csv.renderers import CSVRenderer, PaginatedCSVRenderer

from posthog.renderers import SafeCSVRenderer, SafePaginatedCSVRenderer

# ============================================================
# Should flag: a stock renderer class
# ============================================================


class FlagModuleAlias:
    # ruleid: no-stock-csv-renderer
    renderer_classes = (*api_settings.DEFAULT_RENDERER_CLASSES, csvrenderers.PaginatedCSVRenderer)


class FlagDirectImport:
    # ruleid: no-stock-csv-renderer
    renderer_classes = (*api_settings.DEFAULT_RENDERER_CLASSES, CSVRenderer)


def flag_instance():
    # ruleid: no-stock-csv-renderer
    return PaginatedCSVRenderer().render([])


def flag_streaming():
    # ruleid: no-stock-csv-renderer
    return csvrenderers.CSVStreamingRenderer()


# ============================================================
# Should NOT flag: the safe renderers
# ============================================================


class OkSafePaginated:
    # ok: no-stock-csv-renderer
    renderer_classes = (*api_settings.DEFAULT_RENDERER_CLASSES, SafePaginatedCSVRenderer)


def ok_safe_instance():
    # ok: no-stock-csv-renderer
    return SafeCSVRenderer().render([])


def ok_other_module_attribute():
    # ok: no-stock-csv-renderer
    return csvrenderers.log
