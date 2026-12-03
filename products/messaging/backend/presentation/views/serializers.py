from typing import Any

from django.db import models

from rest_framework import serializers


class EmailTemplateDesignOperation(models.TextChoices):
    UPDATE_CONTENT = "update_content", "update_content"
    UPDATE_COLUMN = "update_column", "update_column"
    UPDATE_ROW = "update_row", "update_row"
    UPDATE_BODY = "update_body", "update_body"
    ADD_CONTENT = "add_content", "add_content"
    REMOVE_CONTENT = "remove_content", "remove_content"
    MOVE_CONTENT = "move_content", "move_content"
    ADD_ROW = "add_row", "add_row"
    REMOVE_ROW = "remove_row", "remove_row"
    REPLACE_NODE = "replace_node", "replace_node"
    INSERT_NODE = "insert_node", "insert_node"
    REMOVE_NODE = "remove_node", "remove_node"
    UPDATE_NODE_ATTRS = "update_node_attrs", "update_node_attrs"
    UPDATE_PAGE = "update_page", "update_page"


DESIGN_OPERATION_TYPES = list(EmailTemplateDesignOperation.values)

# Per-op required fields, validated in DesignOperationSerializer.validate so a malformed op is rejected
# before any are applied (the whole batch is atomic).
_DESIGN_OPERATION_REQUIRED_FIELDS: dict[str, list[str]] = {
    "update_content": ["id", "patch"],
    "update_column": ["id", "patch"],
    "update_row": ["id", "patch"],
    "update_body": ["patch"],
    "add_content": ["column_id", "content"],
    "remove_content": ["id"],
    "move_content": ["id", "column_id"],
    "add_row": ["row"],
    "remove_row": ["id"],
    "replace_node": ["path", "node"],
    "insert_node": ["path", "node"],
    "remove_node": ["path"],
    "update_node_attrs": ["path", "patch"],
    "update_page": ["patch"],
}


class DesignOperationSerializer(serializers.Serializer):
    op = serializers.ChoiceField(
        choices=DESIGN_OPERATION_TYPES,
        help_text=(
            "Design edit. For an email whose design has an emailDocument (the email editor's document), use the "
            "document operations, which address a node by path, its child indexes from the document root, so [0] "
            "is the first block and [1, 0] the first child of the second block: replace_node {path, node}, "
            "insert_node {path, node} (inserts before that index; one past the last child appends), remove_node "
            "{path}, update_node_attrs {path, patch} (deep-merges into the node's attrs, a null leaf deletes the "
            "key) and update_page {patch} (deep-merges into the page style in doc.attrs.page). The rest edit an "
            "older Unlayer design by block id. update_content {id, patch}: deep-merge patch into the content block's fields (a null "
            "leaf deletes that key) — the surgical path, e.g. change just values.text. update_row / update_column "
            "{id, patch} and update_body {patch}: same deep-merge for row/column/body-level settings. add_content "
            "{column_id, content, index?}: insert a content block into a column (id and Unlayer numbering are "
            "filled in for you). remove_content {id} / move_content {id, column_id, index?}: delete or relocate a "
            "block. add_row {row, index?} / remove_row {id}: add or delete a row."
        ),
    )
    id = serializers.CharField(
        required=False,
        help_text="Target node id. Required for update_content/column/row, remove_content, remove_row, move_content.",
    )
    column_id = serializers.CharField(
        required=False, help_text="Target column id. Required for add_content and move_content."
    )
    patch = serializers.JSONField(
        required=False,
        help_text=(
            "update_* only. For update_node_attrs, the node attrs to change, and for update_page, the page style to "
            "change, e.g. {bodyBackgroundColor: '#f5f5f5'}. Otherwise partial fields deep-merged into the existing node; a null leaf deletes that key. "
            "e.g. {values: {text: '<p>Hi</p>'}} changes only the block's text."
        ),
    )
    content = serializers.JSONField(
        required=False,
        help_text=(
            "add_content only. A content block {type, values: {...}}; omit id and values._meta — they're assigned "
            "server-side. type is one of text, heading, button, image, divider, html, etc."
        ),
    )
    row = serializers.JSONField(
        required=False,
        help_text=(
            "add_row only. A full row {cells, columns: [{contents: [...], values}], values}; ids and Unlayer "
            "numbering are assigned server-side for the row and everything nested in it."
        ),
    )
    path = serializers.ListField(
        child=serializers.IntegerField(min_value=0),
        required=False,
        allow_empty=False,
        max_length=32,
        help_text="Document operations only. Child indexes from the document root to the node, e.g. [2] or [1, 0].",
    )
    node = serializers.JSONField(
        required=False,
        help_text="replace_node and insert_node only. A document node, e.g. {type: 'paragraph', content: [...]}.",
    )
    index = serializers.IntegerField(
        required=False,
        help_text="add_*/move_content only. 0-based insert position; omit to append to the end.",
    )

    def validate(self, data: Any) -> Any:
        op = data["op"]
        missing = [field for field in _DESIGN_OPERATION_REQUIRED_FIELDS[op] if data.get(field) is None]
        if missing:
            raise serializers.ValidationError(f"op '{op}' requires: {', '.join(missing)}")
        if op in (
            "update_content",
            "update_column",
            "update_row",
            "update_body",
            "update_node_attrs",
            "update_page",
        ) and not isinstance(data.get("patch"), dict):
            raise serializers.ValidationError(f"{op} 'patch' must be an object")
        if op == "add_content" and not isinstance(data.get("content"), dict):
            raise serializers.ValidationError("add_content 'content' must be an object")
        if op == "add_row" and not isinstance(data.get("row"), dict):
            raise serializers.ValidationError("add_row 'row' must be an object")
        if op in ("replace_node", "insert_node") and not isinstance(data.get("node"), dict):
            raise serializers.ValidationError(f"{op} 'node' must be an object")
        return data
