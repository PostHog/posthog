import math
from functools import partial
from typing import Any

from django.contrib.auth.models import AnonymousUser
from django.db import models

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from posthog.hogql.errors import BaseHogQLError, ExposedHogQLError

from posthog.exceptions import Conflict
from posthog.models import Team, User
from posthog.ph_client import get_feature_flag_or_none
from posthog.utils import flag_identity, get_safe_cache, safe_cache_set


def notebook_app_builder_enabled(user: User | AnonymousUser, team: Team) -> bool:
    if not isinstance(user, User):
        return False
    identity = flag_identity(user, team, team.organization)
    if identity is None:
        return False
    evaluate = partial(
        get_feature_flag_or_none,
        "notebook-app-builder",
        identity.distinct_id,
        groups=identity.groups,
        group_properties=identity.group_properties,
        person_properties=identity.person_properties,
        send_feature_flag_events=False,
    )
    local = evaluate(only_evaluate_locally=True)
    if local is not None:
        return local is True

    cache_key = f"notebooks:app-builder:{team.pk}:{user.pk}"
    cached = get_safe_cache(cache_key)
    if cached is not None:
        return cached is True
    enabled = evaluate() is True
    safe_cache_set(cache_key, enabled, timeout=30)
    return enabled


def update_app_revision(validated_data: dict[str, Any], current_revision: int) -> None:
    revision = validated_data.pop("app_revision", None)
    if "app_draft" in validated_data or "app_published" in validated_data:
        if revision != current_revision:
            raise Conflict("Someone else edited the app. Reload the app builder before saving.")
        validated_data["app_revision"] = current_revision + 1


class NotebookAppBlockKind(models.TextChoices):
    CELL = "cell", "Notebook cell"
    WIDGET = "widget", "App widget"
    TEXT = "text", "Text"
    INPUT = "input", "Input"
    DIVIDER = "divider", "Divider"


class NotebookAppInputKind(models.TextChoices):
    AUTO = "auto", "Automatic"
    SELECT = "select", "Dropdown"
    QUERY_SELECT = "query_select", "Query dropdown"
    DATE_RANGE = "date_range", "Date range"
    SLIDER = "slider", "Slider"
    TABLE = "table", "Editable table"


class NotebookAppCellDisplay(models.TextChoices):
    OUTPUT = "output", "Output"
    SOURCE = "source", "Source"
    BOTH = "both", "Source and output"


class CompiledSelectionConditionField(serializers.ListField):
    def get_value(self, dictionary: Any) -> Any:
        # A stored layout can include bytecode from an earlier save. Only the server compiles the current condition.
        return serializers.empty


class NotebookAppSelectionSerializer(serializers.Serializer):
    column = serializers.CharField(max_length=256, help_text="Result column whose selected value sets the input.")
    variable = serializers.CharField(max_length=80, help_text="Published input to update.")
    tab_id = serializers.CharField(
        max_length=80, allow_blank=True, default="", help_text="Tab to open after selection."
    )
    condition = serializers.CharField(
        max_length=1200, allow_blank=True, default="", help_text="Optional Hog condition over row, value, and inputs."
    )
    condition_bytecode = CompiledSelectionConditionField(
        child=serializers.JSONField(),
        required=False,
        help_text="Hog bytecode compiled by the server for this selection.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        from posthog.hogql.compiler.bytecode import to_bytecode

        try:
            attrs["condition_bytecode"] = to_bytecode(attrs["condition"]) if attrs["condition"] else []
        except ExposedHogQLError as error:
            raise serializers.ValidationError({"condition": str(error)}) from error
        except (BaseHogQLError, RecursionError) as error:
            raise serializers.ValidationError(
                {"condition": "Could not compile this condition. Try a simpler expression."}
            ) from error
        return attrs


class NotebookCanvasExportSerializer(serializers.Serializer):
    slot = serializers.CharField(max_length=128, help_text="Dataframe slot read by the React canvas.")
    source_node_id = serializers.CharField(
        max_length=160, help_text="Stable ID of the notebook SQL cell supplying this slot."
    )


class NotebookAppBlockSerializer(serializers.Serializer):
    id = serializers.CharField(max_length=80, help_text="Stable component identifier within the app.")
    kind = serializers.ChoiceField(choices=NotebookAppBlockKind.choices, help_text="Type of app component.")
    tab_id = serializers.CharField(max_length=80, help_text="Tab containing this component.")
    title = serializers.CharField(max_length=256, allow_blank=True, default="", help_text="Optional component title.")
    width = serializers.IntegerField(min_value=1, max_value=12, default=12, help_text="Width in a twelve-column grid.")
    height = serializers.IntegerField(
        min_value=120, max_value=1600, required=False, help_text="Card height in pixels. Omit for automatic height."
    )
    node_id = serializers.CharField(
        max_length=160, allow_blank=True, default="", help_text="Source notebook cell ID or app widget placement ID."
    )
    widget_version_id = serializers.UUIDField(
        required=False, help_text="Generated version frozen in this app release. Assigned by the server on publication."
    )
    canvas_exports: serializers.ListSerializer[dict[str, Any]] = serializers.ListSerializer(
        child=NotebookCanvasExportSerializer(),
        required=False,
        max_length=32,
        help_text="Make this app widget or existing Widget cell the canvas. Only the listed native SQL outputs may enter it. An empty list grants no data.",
    )
    text = serializers.CharField(
        max_length=20000, allow_blank=True, default="", help_text="Markdown for a text component."
    )
    variable = serializers.CharField(
        max_length=80, allow_blank=True, default="", help_text="Notebook variable controlled by an input."
    )
    end_variable = serializers.CharField(
        max_length=80, allow_blank=True, default="", help_text="End date variable for a date range."
    )
    input_kind = serializers.ChoiceField(
        choices=NotebookAppInputKind.choices, default="auto", help_text="Control used for an input."
    )
    table_columns = serializers.ListField(
        child=serializers.CharField(max_length=80),
        max_length=9,
        required=False,
        help_text="Additional list variables displayed alongside the first column of a table input.",
    )
    option_column = serializers.CharField(
        max_length=256,
        allow_blank=True,
        trim_whitespace=False,
        default="",
        help_text="Column supplying choices for a query dropdown.",
    )
    options = serializers.ListField(
        child=serializers.CharField(max_length=1000),
        max_length=100,
        default=list,
        help_text="Allowed values for a dropdown.",
    )
    selection = NotebookAppSelectionSerializer(
        required=False, allow_null=True, help_text="Action when a viewer selects a result."
    )
    min = serializers.FloatField(default=0, help_text="Slider minimum.")
    max = serializers.FloatField(default=100, help_text="Slider maximum.")
    step = serializers.FloatField(default=1, min_value=0.000001, help_text="Slider increment.")
    display = serializers.ChoiceField(
        choices=NotebookAppCellDisplay.choices,
        default="output",
        help_text="Whether to display cell source, output, or both.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        attrs.pop("widget_version_id", None)
        if not all(math.isfinite(attrs[field]) for field in ("min", "max", "step")):
            raise serializers.ValidationError("Slider settings must be finite numbers.")
        if attrs["kind"] == "cell" and not attrs["node_id"]:
            raise serializers.ValidationError({"node_id": "Choose a notebook cell."})
        if attrs["kind"] == "widget":
            self._validate_app_widget(attrs)
        if attrs["kind"] == "input" and not attrs["variable"]:
            raise serializers.ValidationError({"variable": "Choose a notebook variable."})
        if attrs.get("table_columns"):
            columns = [attrs["variable"], *attrs["table_columns"]]
            if attrs["kind"] != "input" or attrs["input_kind"] != "table" or len(columns) != len(set(columns)):
                raise serializers.ValidationError({"table_columns": "Choose distinct list variables for the table."})
        if attrs["input_kind"] == "query_select" and attrs["kind"] != "input":
            raise serializers.ValidationError("Query dropdowns must be input components.")
        if attrs["min"] >= attrs["max"]:
            raise serializers.ValidationError({"max": "Maximum must be greater than minimum."})
        return attrs

    def _validate_app_widget(self, attrs: dict[str, Any]) -> None:
        if not attrs["node_id"].startswith("app-widget-") or len(attrs["node_id"]) > 128:
            raise serializers.ValidationError({"node_id": "Use an app widget ID beginning with app-widget-."})
        if "canvas_exports" not in attrs:
            raise serializers.ValidationError("Choose the data exported to this app widget.")


class NotebookAppTabSerializer(serializers.Serializer):
    id = serializers.CharField(max_length=80, help_text="Stable tab identifier.")
    title = serializers.CharField(max_length=80, help_text="Tab label.")


class NotebookAppPresentation(models.TextChoices):
    CANVAS = "canvas", "Canvas"
    GRID = "grid", "Grid"


class NotebookChartColor(models.TextChoices):
    BLUE = "blue", "Blue"
    PURPLE = "purple", "Purple"
    GREEN = "green", "Green"
    ORANGE = "orange", "Orange"
    RED = "red", "Red"


class NotebookChartNumberFormat(models.TextChoices):
    NUMBER = "number", "Number"
    INTEGER = "integer", "Whole number"
    COMPACT = "compact", "Compact"
    PERCENT = "percent", "Percent"


class NotebookChartAppearanceSerializer(serializers.Serializer):
    id = serializers.RegexField(
        r"^[a-zA-Z0-9_-]+$", max_length=80, help_text="Stable ID of a generated chart or metric wrapper."
    )
    title = serializers.CharField(
        max_length=256, allow_blank=True, required=False, help_text="Title displayed above the chart or metric."
    )
    color = serializers.ChoiceField(
        choices=NotebookChartColor.choices, required=False, help_text="Chart palette accent."
    )
    number_format = serializers.ChoiceField(
        choices=NotebookChartNumberFormat.choices,
        required=False,
        help_text="Number formatting; percent expects a fraction between zero and one.",
    )
    show_legend = serializers.BooleanField(required=False, help_text="Whether to display the chart legend.")


class NotebookAppLayoutSerializer(serializers.Serializer):
    chart_settings: serializers.ListSerializer[dict[str, Any]] = serializers.ListSerializer(
        child=NotebookChartAppearanceSerializer(),
        required=False,
        max_length=64,
        help_text="Appearance overrides for generated chart and metric wrappers, keyed by their stable IDs. Saved and published with the app, without regenerating code.",
    )

    def validate_chart_settings(self, settings: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if len({setting["id"] for setting in settings}) != len(settings):
            raise serializers.ValidationError("Chart IDs must be unique.")
        return settings

    presentation = serializers.ChoiceField(
        choices=NotebookAppPresentation.choices,
        required=False,
        help_text="A full-page React widget or a grid of notebook cells. A canvas draft can start without a widget.",
    )
    title = serializers.CharField(
        max_length=256, allow_blank=True, default="", help_text="App title, falling back to the notebook title."
    )
    description = serializers.CharField(
        max_length=2000, allow_blank=True, default="", help_text="Description displayed below the app title."
    )
    full_width = serializers.BooleanField(
        default=False, help_text="Use all available width instead of a centered page."
    )
    tabs: serializers.ListSerializer[dict[str, Any]] = serializers.ListSerializer(
        child=NotebookAppTabSerializer(), allow_empty=False, max_length=20, help_text="Ordered app tabs."
    )
    blocks: serializers.ListSerializer[dict[str, Any]] = serializers.ListSerializer(
        child=NotebookAppBlockSerializer(),
        max_length=100,
        help_text="Ordered components, arranged in rows within each tab.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        tab_ids = [tab["id"] for tab in attrs["tabs"]]
        block_ids = [block["id"] for block in attrs["blocks"]]
        if len(set(tab_ids)) != len(tab_ids) or len(set(block_ids)) != len(block_ids):
            raise serializers.ValidationError("Tab and component IDs must be unique.")
        if any(block["tab_id"] not in tab_ids for block in attrs["blocks"]):
            raise serializers.ValidationError("Every component must belong to an existing tab.")
        inputs = {block["variable"] for block in attrs["blocks"] if block["kind"] == "input"}
        for block in attrs["blocks"]:
            if selection := block.get("selection"):
                if block["kind"] != "cell" or selection["variable"] not in inputs:
                    raise serializers.ValidationError("A result selection must set an input included in the app.")
                if selection["tab_id"] and selection["tab_id"] not in tab_ids:
                    raise serializers.ValidationError("Choose an existing tab for the result selection.")
        canvases = [block for block in attrs["blocks"] if "canvas_exports" in block]
        if attrs.get("presentation") == "grid" and canvases:
            raise serializers.ValidationError("Switch the draft to canvas to use a full-page widget.")
        if attrs.get("presentation") == "canvas" and not canvases:
            if len(tab_ids) != 1 or any(block["kind"] != "input" for block in attrs["blocks"]):
                raise serializers.ValidationError("Choose a widget for the canvas or use a grid for notebook cells.")
        if canvases:
            root = canvases[0]
            if (
                len(canvases) != 1
                or len(tab_ids) != 1
                or root["kind"] not in ("cell", "widget")
                or root["display"] != "output"
                or any(block is not root and block["kind"] != "input" for block in attrs["blocks"])
            ):
                raise serializers.ValidationError(
                    "A canvas app contains one output cell and optional inputs on a single tab."
                )
            slots = [item["slot"] for item in root["canvas_exports"]]
            if len(set(slots)) != len(slots):
                raise serializers.ValidationError("Each canvas slot must have exactly one source.")
        return attrs


@extend_schema_field(NotebookAppLayoutSerializer)
class NotebookAppLayoutField(serializers.JSONField):
    def to_internal_value(self, data: Any) -> dict[str, Any]:
        # A PATCH replaces the whole JSON column, so nested fields must be complete even on a partial request.
        serializer = NotebookAppLayoutSerializer(data=data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data
