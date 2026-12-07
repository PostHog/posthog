from uuid import UUID, uuid4

import pytest
from posthog.test.base import APIBaseTest
from unittest.mock import patch

from products.tasks.backend.facade import api
from products.tasks.backend.facade.contracts import TaskRunDTO
from products.tasks.backend.facade.model_catalogue import GatewayModel, offered_model_choices
from products.tasks.backend.facade.testing import mock_gateway_model_listing


@pytest.fixture(autouse=True)
def gateway_model_listing():
    models = tuple(
        GatewayModel(id=choice.model, owned_by="", context_window=choice.context_window or 0)
        for choice in offered_model_choices()
    )
    with mock_gateway_model_listing(models):
        yield


@pytest.fixture(autouse=True)
def hogs_release_flags():
    with patch(
        "posthog.permissions.posthog_feature_flag_enabled",
        side_effect=lambda flag, *args, **kwargs: flag == "hogs",
    ):
        yield


class TopicsTestCase(APIBaseTest):
    def run_details(self, run_id: UUID | str) -> TaskRunDTO:
        run = api.get_task_run(run_id, self.team.pk)
        assert run is not None
        return run

    def _send(
        self, topic: str | UUID, command: dict, expected: str | None = "applied", *, key: UUID | None = None
    ) -> dict:
        response = self.client.post(
            f"/api/projects/{self.team.pk}/hogs/v1/commands/",
            {"commands": [{"id": str(key or uuid4()), "topic": str(topic), "command": command}]},
            format="json",
        )
        assert response.status_code == 200, response.content
        result = response.json()["results"][0]
        if expected is not None:
            assert result["status"] == expected, response.content
        return result

    def _chat_reply(self, url: str, run_id: UUID) -> str:
        threads = self.client.get(url).json()["state"]["threads"]
        return next(
            reply["text"]
            for thread in threads
            for outcome in thread["outcomes"]
            if (reply := outcome.get("Reply")) and reply.get("run") == str(run_id)
        )
