import os
from typing import Any

from django import forms
from django.contrib import messages
from django.db import transaction
from django.http import HttpRequest, HttpResponse

import structlog

from posthog.admin.console.registry import console
from posthog.admin.console.tools import Cell, ConsoleTool, Notice, Page, Row, Stat, Stats, Table, ToolOperation
from posthog.api.instance_settings import moved_settings_needing_env_vars
from posthog.dataclasses import frozen
from posthog.models.instance_setting import InstanceSetting
from posthog.settings import CONSTANCE_CONFIG, CONSTANCE_DATABASE_PREFIX, SETTINGS_MOVED_TO_ENV
from posthog.utils import pluralize

logger = structlog.get_logger(__name__)


@frozen
class StoredSettingRow:
    row_key: str
    key: str
    why: str


@frozen
class UnusedSettings:
    deletable: tuple[StoredSettingRow, ...]
    # Moved settings whose env var does not hold the stored value yet. Deleting the row would lose the value.
    needs_env_var: tuple[StoredSettingRow, ...]


def find_unused_settings() -> UnusedSettings:
    """Stored rows that no code reads. Returns keys only, so no stored value can reach the page."""
    env_var_status = {moved["key"]: moved["status"].label for moved in moved_settings_needing_env_vars()}
    deletable: list[StoredSettingRow] = []
    waiting: list[StoredSettingRow] = []
    for row in InstanceSetting.objects.only("key", "raw_value").order_by("key"):
        key = row.key.removeprefix(CONSTANCE_DATABASE_PREFIX)
        if row.key == key:
            deletable.append(StoredSettingRow(row_key=row.key, key=key, why="Not an instance setting key"))
        elif key in CONSTANCE_CONFIG:
            continue
        elif key not in SETTINGS_MOVED_TO_ENV:
            deletable.append(StoredSettingRow(row_key=row.key, key=key, why="No longer a setting"))
        elif key in env_var_status:
            waiting.append(StoredSettingRow(row_key=row.key, key=key, why=f"{env_var_status[key]}."))
        # A matching code default is no proof the value was copied: self-hosted upgrades read it from this row.
        elif row.value not in ("", None) and not os.environ.get(key):
            waiting.append(StoredSettingRow(row_key=row.key, key=key, why="Matches the code default, env var not set."))
        else:
            deletable.append(StoredSettingRow(row_key=row.key, key=key, why="Moved to an env var"))
    return UnusedSettings(deletable=tuple(deletable), needs_env_var=tuple(waiting))


def _rows_table(rows: tuple[StoredSettingRow, ...], *, title: str, empty_text: str) -> Table:
    return Table(
        title=title,
        columns=("Setting", "Why"),
        rows=tuple(Row(cells=(Cell(text=row.key, mono=True), Cell(text=row.why))) for row in rows),
        empty_text=empty_text,
    )


class DeleteUnusedSettingsForm(forms.Form):
    keys = forms.MultipleChoiceField(label="Settings to delete", widget=forms.CheckboxSelectMultiple)
    reason = forms.CharField(label="Reason", widget=forms.Textarea(attrs={"rows": 3}))

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        # Choices come from the database on every bind, so the confirm refuses a row that is no longer unused.
        field = self.fields["keys"]
        assert isinstance(field, forms.MultipleChoiceField)
        field.choices = [(row.row_key, row.key) for row in find_unused_settings().deletable]


def preview_delete(request: HttpRequest, form: forms.Form) -> Page:
    keys = set(form.cleaned_data["keys"])
    rows = tuple(row for row in find_unused_settings().deletable if row.row_key in keys)
    return Page(
        blocks=(
            Notice(text=f"Deletes {pluralize(len(rows), 'stored row')}. Stored values are not shown."),
            _rows_table(rows, title="Rows to delete", empty_text="No rows selected."),
        )
    )


def delete_unused(request: HttpRequest, form: forms.Form | None) -> HttpResponse | Page | None:
    assert form is not None
    with transaction.atomic():
        # Lock the rows, then check again, so a value changed since the preview is never deleted.
        list(InstanceSetting.objects.select_for_update().filter(key__in=form.cleaned_data["keys"]))
        still_unused = {row.row_key for row in find_unused_settings().deletable}
        row_keys = [key for key in form.cleaned_data["keys"] if key in still_unused]
        deleted, _ = InstanceSetting.objects.filter(key__in=row_keys).delete()
    logger.info("admin_console_unused_instance_settings_deleted", keys=row_keys, deleted=deleted)
    messages.success(request, f"Deleted {pluralize(deleted, 'unused instance setting')}.")
    return None


@console.register_tool
class UnusedInstanceSettingsTool(ConsoleTool):
    key = "unused-instance-settings"
    title = "Unused instance settings"
    owner = None
    group = "Infrastructure"
    description = "Finds stored instance settings that no code reads, and deletes them after a preview."

    def page(self, request: HttpRequest) -> Page:
        unused = find_unused_settings()
        return Page(
            blocks=(
                Notice(
                    text=(
                        "These rows are left over from settings that were removed or moved to env vars. "
                        "Nothing reads them. Stored values are never shown here."
                    )
                ),
                Stats(
                    items=(
                        Stat(label="Unused rows", value=str(len(unused.deletable))),
                        Stat(label="Waiting for an env var", value=str(len(unused.needs_env_var))),
                    )
                ),
                _rows_table(unused.deletable, title="Unused rows", empty_text="No unused rows."),
                _rows_table(
                    unused.needs_env_var,
                    title="Waiting for an env var",
                    empty_text="Every moved setting has its env var set.",
                ),
            )
        )

    def operations(self, request: HttpRequest) -> list[ToolOperation]:
        deletable = find_unused_settings().deletable
        if not deletable:
            return []
        return [
            ToolOperation(
                key="delete",
                label="Delete unused settings",
                handler=delete_unused,
                preview=preview_delete,
                danger=True,
                form_class=DeleteUnusedSettingsForm,
                form_initial={"keys": [row.row_key for row in deletable]},
                description="Deletes the selected stored rows. Nothing reads them, so no behavior changes.",
                undo_hint="A deleted value cannot be restored. Set the setting again to store a new value.",
            )
        ]
