import os
import re
import json

from posthog.test.base import BaseTest
from unittest.mock import patch

from django.test import override_settings

from posthog.admin.console.instance_settings_tool import find_unused_settings
from posthog.models.instance_setting import InstanceSetting

TOOL_URL = "/admin/console/tools/unused-instance-settings/"
PREFIX = "constance:posthog:"


@override_settings(EMAIL_HOST="smtp.example.com", EMAIL_PORT=25, SLACK_APP_CLIENT_SECRET="")
class TestUnusedInstanceSettingsTool(BaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.user.is_staff = True
        self.user.save()
        self.client.force_login(self.user)
        self.enterContext(patch.dict(os.environ, {"EMAIL_HOST": "smtp.example.com"}))
        os.environ.pop("EMAIL_PORT", None)
        for key, value in [
            (PREFIX + "RATE_LIMIT_ENABLED", True),
            (PREFIX + "HEATMAP_SAMPLE_N", "removed-value-123"),
            (PREFIX + "EMAIL_HOST", "smtp.example.com"),
            (PREFIX + "EMAIL_PORT", 25),
            (PREFIX + "SLACK_APP_CLIENT_SECRET", "moved-secret-456"),
            ("stray-row", "stray-value-789"),
        ]:
            InstanceSetting.objects.create(key=key, raw_value=json.dumps(value))

    def test_finds_unused_rows_and_deletes_only_selected_ones_without_showing_values(self) -> None:
        unused = find_unused_settings()
        assert [row.row_key for row in unused.deletable] == [
            PREFIX + "EMAIL_HOST",
            PREFIX + "HEATMAP_SAMPLE_N",
            "stray-row",
        ]
        assert [row.key for row in unused.needs_env_var] == ["EMAIL_PORT", "SLACK_APP_CLIENT_SECRET"]

        page = self.client.get(TOOL_URL).content.decode()
        preview = self.client.post(
            f"{TOOL_URL}delete/",
            {"keys": [PREFIX + "HEATMAP_SAMPLE_N", PREFIX + "EMAIL_HOST"], "reason": "Clean up leftovers"},
        )
        token = re.search(r'name="confirm_token" value="([^"]+)"', preview.content.decode())
        assert token is not None, "The preview page has no confirm button"

        self.client.post(f"{TOOL_URL}delete/", {"confirm_token": token.group(1)})

        for content in (page, preview.content.decode()):
            assert not re.search(r"removed-value-123|moved-secret-456|stray-value-789", content)
        assert set(InstanceSetting.objects.values_list("key", flat=True)) == {
            PREFIX + "RATE_LIMIT_ENABLED",
            PREFIX + "EMAIL_PORT",
            PREFIX + "SLACK_APP_CLIENT_SECRET",
            "stray-row",
        }
