import pytest
from unittest.mock import patch

from products.tasks.backend.facade.model_catalogue import GatewayModel, offered_model_choices


@pytest.fixture(autouse=True)
def gateway_model_listing():
    models = tuple(
        GatewayModel(id=choice.model, owned_by="", context_window=choice.context_window or 0)
        for choice in offered_model_choices()
    )
    with patch(
        "products.tasks.backend.logic.services.model_catalogue.list_gateway_models",
        return_value=models,
    ):
        yield


@pytest.fixture(autouse=True)
def hogs_release_flags():
    with patch(
        "posthog.permissions.posthog_feature_flag_enabled",
        side_effect=lambda flag, *args, **kwargs: flag == "hogs",
    ):
        yield
