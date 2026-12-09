import re
import hmac
import json
import time
import hashlib
import ipaddress
from collections.abc import Callable
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from urllib.parse import parse_qs, quote, urlencode, urlparse
from uuid import uuid4

import pytest
import time_machine
from posthog.test.base import APIBaseTest
from unittest.mock import ANY, MagicMock, patch

from django.conf import settings
from django.core.cache import cache
from django.core.signing import TimestampSigner
from django.db import connection
from django.test import SimpleTestCase, override_settings
from django.test.client import Client as HttpClient
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

import requests
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fakeredis import FakeConnection
from loginas import settings as loginas_settings
from parameterized import parameterized
from prometheus_client import REGISTRY
from redis.exceptions import RedisError
from requests_oauthlib import OAuth1
from rest_framework import status
from rest_framework.exceptions import ValidationError
from slack_sdk.errors import SlackApiError
from slack_sdk.http_retry.builtin_handlers import ConnectionErrorRetryHandler
from structlog.testing import capture_logs

from posthog.accessible_teams import AccessibleTeams
from posthog.api.github_callback.personal_state import usable_personal_github_token
from posthog.api.github_callback.state import store_unified_authorize_state
from posthog.api.github_callback.team_services import (
    GITHUB_LINK_EXISTING_ERROR_ORPHAN_INSTALLATION,
    GITHUB_LINK_EXISTING_ERROR_PERSONAL_GITHUB_REQUIRED,
    authorize_link_existing_installation,
    link_existing_team_github_integration,
    list_org_github_installations,
)
from posthog.api.github_callback.types import FlowKind, GitHubAuthorizeState
from posthog.api.integration import IntegrationSerializer, IntegrationViewSet
from posthog.auth import CONNECTION_MARKER_HEADER, CONNECTION_SCOPES_HEADER
from posthog.constants import AvailableFeature
from posthog.credentials_service.errors import (
    CredentialsServiceFailure,
    CredentialsServiceUnreachableError,
    SecretInRecoveryError,
)
from posthog.egress.github.transport import GitHubEgressBudgetExhausted
from posthog.egress.limiter.policies import Priority
from posthog.egress.slack.client import SlackObservabilityHandler
from posthog.integrations import IntegrationManager, IntegrationNotFound, IntegrationReader, IntegrationRecord
from posthog.integrations.testing import fake_integrations_backend
from posthog.models.activity_logging.activity_log import ActivityLog, apply_activity_visibility_restrictions
from posthog.models.integration import (
    ANY as ANY_AUTH_TYPE,
    ERROR_TOKEN_REFRESH_FAILED,
    GITHUB_REPOSITORY_REFRESH_COOLDOWN_SECONDS,
    PRIVATE_CHANNEL_WITHOUT_ACCESS,
    SLACK_INTEGRATION_KINDS,
    STRIPE_POSTHOG_SECRET_NAMES,
    WAREHOUSE_SOURCE_TYPE_CONFIG_KEY,
    Assignee,
    AssigneeLookupFailed,
    AuthTypeSelector,
    EmailIntegration,
    GitHubInstallationAccess,
    GitHubIntegration,
    GitHubIntegrationError,
    GitHubUserAuthorization,
    Integration,
    ReconnectRequired,
    SlackIntegration,
    StripeIntegration,
    github_account_type,
)
from posthog.models.integration.databricks import NOT_A_DATABRICKS_HOST_MESSAGE
from posthog.models.integration.github_audit import GitHubAudit, GitHubAuditPayload
from posthog.models.integration.gitlab import GitLabProject
from posthog.models.integration.model import integration_model
from posthog.models.integration.twitter_ads import TwitterAdsIntegration
from posthog.models.oauth import OAuthAccessToken, OAuthApplication, OAuthRefreshToken
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.organization_ip_restrictions import OrganizationIPRestrictions
from posthog.models.personal_api_key import PersonalAPIKey
from posthog.models.team import Team
from posthog.models.user import User
from posthog.models.user_integration import (
    GitHubInstallRequest,
    ReauthorizationRequired,
    UserGitHubIntegration,
    UserIntegration,
)
from posthog.models.utils import hash_key_value
from posthog.personal_api_key_minting import mint_personal_api_key
from posthog.rate_limit import GitHubRepositoryRefreshThrottle
from posthog.slack.channels import is_shared_channel
from posthog.test.id_jag import id_jag_access_token

from products.access_control.backend.models.access_control import AccessControl
from products.batch_exports.backend.facade import testing as batch_exports_testing
from products.batch_exports.backend.facade.enums import BatchExportDestinationType
from products.cdp.backend.models import HogFunction
from products.cdp.backend.models.hog_function_template import HogFunctionTemplate
from products.tasks.backend.facade.contracts import InProgressGithubRunsDTO
from products.warehouse_sources.backend.facade.types import ExternalDataSourceType
from products.warehouse_sources.backend.models.external_data_destination import ExternalDataDestination
from products.warehouse_sources.backend.models.external_data_source import ExternalDataSource
from products.workflows.backend.facade.contracts import EmailDomainVerification, WorkflowSummary
from products.workflows.backend.facade.testing import create_workflow_for_test


def _p256_public_pem() -> str:
    return (
        ec.generate_private_key(ec.SECP256R1())
        .public_key()
        .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
        .decode()
    )


class TestSlackIntegration:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.user = User.objects.create(email="test@posthog.com")
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")

        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
        )

    def test_slack_client_unchanged_without_timeout(self):
        client = SlackIntegration(self.integration).client

        # Only a caller that passes `timeout_seconds` changes the client; every other caller of
        # `post_message` keeps slack_sdk's defaults.
        assert client.timeout == 30
        assert [type(handler) for handler in client.retry_handlers] == [
            SlackObservabilityHandler,
            ConnectionErrorRetryHandler,
        ]

    def test_slack_client_with_timeout_drops_the_connection_retry(self):
        client = SlackIntegration(self.integration, timeout_seconds=4).client

        assert client.timeout == 4
        assert [type(handler) for handler in client.retry_handlers] == [SlackObservabilityHandler]
        assert not any(isinstance(handler, ConnectionErrorRetryHandler) for handler in client.retry_handlers)

    @patch("posthog.models.integration.slack.WebClient")
    def test_list_channels_with_access(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        mock_client.conversations_list.return_value = {
            "channels": [
                {"id": "C123", "name": "a_channel", "is_private": False, "is_ext_shared": False},
                {"id": "C456", "name": "b_channel", "is_private": False, "is_ext_shared": False},
                {"id": "C789", "name": "c_channel", "is_private": False, "is_ext_shared": False},
            ],
            "response_metadata": {"next_cursor": ""},
        }

        mock_client.users_conversations.return_value = {
            "channels": [
                {
                    "id": "CP123",
                    "name": "d_private_channel",
                    "is_private": True,
                    "is_ext_shared": False,
                }
            ],
            "response_metadata": {"next_cursor": ""},
        }

        slack = SlackIntegration(self.integration)

        channels = slack.list_channels(True, "test_user_id")

        mock_client.conversations_list.assert_called_once_with(
            exclude_archived=True, types="public_channel", limit=1000, cursor=None
        )
        mock_client.users_conversations.assert_called_once_with(
            exclude_archived=True, types="private_channel", limit=1000, cursor=None, user="test_user_id"
        )

        assert len(channels) == 4
        assert channels[0]["id"] == "C123"
        assert channels[0]["name"] == "a_channel"
        assert channels[3]["id"] == "CP123"
        assert channels[3]["name"] == "d_private_channel"

    @patch("posthog.models.integration.slack.WebClient")
    def test_list_channels_keeps_only_the_fields_the_api_serves(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client
        mock_client.conversations_list.return_value = {
            "channels": [
                {
                    "id": "C123",
                    "name": "a_channel",
                    "is_private": False,
                    "is_ext_shared": False,
                    "topic": {"value": "x" * 200, "creator": "U1", "last_set": 1},
                    "purpose": {"value": "y" * 400, "creator": "U1", "last_set": 1},
                    "shared_team_ids": ["T1"],
                    "previous_names": ["old_name"],
                }
            ],
            "response_metadata": {"next_cursor": ""},
        }
        mock_client.users_conversations.return_value = {"channels": [], "response_metadata": {"next_cursor": ""}}

        channels = SlackIntegration(self.integration).list_channels(True, "test_user_id")

        assert set(channels[0]) == {
            "id",
            "name",
            "is_private",
            "is_member",
            "is_ext_shared",
            "is_pending_ext_shared",
            "is_shared",
            "is_private_without_access",
        }

    @patch("posthog.models.integration.slack.WebClient")
    def test_list_public_channels_keeps_every_shared_flag(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client
        mock_client.conversations_list.return_value = {
            "channels": [
                {
                    "id": "C123",
                    "name": "shared_with_another_org",
                    "is_private": False,
                    "is_ext_shared": False,
                    "is_pending_ext_shared": False,
                    "is_shared": True,
                    "purpose": {"value": "z" * 400, "creator": "U1", "last_set": 1},
                }
            ],
            "response_metadata": {"next_cursor": ""},
        }

        channels = SlackIntegration(self.integration).list_public_channels()

        # posthog.slack.channels reads all three flags to keep an internal message out of a channel
        # shared beyond the workspace. A dropped flag reads as not shared.
        assert is_shared_channel(channels[0])

    @patch("posthog.models.integration.slack.WebClient")
    def test_list_channels_follows_the_cursor_past_ten_pages(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        # Slack returns fewer channels than the requested limit whenever it likes, so a workspace
        # needs more pages than its channel count suggests. A page-count cap drops the remainder
        # with no error, and the channel it drops reads to the user as "the app is not in it".
        pages = 15

        def conversations_list(cursor=None, **kwargs):
            page = int(cursor or 0)
            return {
                "channels": [
                    {"id": f"C{page}", "name": f"channel_{page:02d}", "is_private": False, "is_ext_shared": False}
                ],
                "response_metadata": {"next_cursor": str(page + 1) if page + 1 < pages else ""},
            }

        mock_client.conversations_list.side_effect = conversations_list
        mock_client.users_conversations.return_value = {"channels": [], "response_metadata": {"next_cursor": ""}}

        channels = SlackIntegration(self.integration).list_channels(True, "test_user_id")

        assert len(channels) == pages
        assert channels[-1]["name"] == "channel_14"

    @patch("posthog.models.integration.slack.WebClient")
    def test_list_channels_records_a_listing_it_had_to_cut_short(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        # A cap that stops a listing early is the failure this whole change is about: the caller
        # cannot tell a partial list from a complete one, so the cap has to leave a trail.
        mock_client.conversations_list.side_effect = lambda cursor=None, **kwargs: {
            "channels": [
                {"id": f"C{cursor or 0}", "name": f"channel_{cursor or 0}", "is_private": False, "is_ext_shared": False}
            ],
            "response_metadata": {"next_cursor": str(int(cursor or 0) + 1)},
        }
        mock_client.users_conversations.return_value = {"channels": [], "response_metadata": {"next_cursor": ""}}

        with patch("posthog.models.integration.slack.SLACK_LISTING_MAX_REQUESTS", 3):
            with patch("posthog.models.integration.slack.slack_listing_truncated_counter") as mock_counter:
                channels = SlackIntegration(self.integration).list_channels(True, "test_user_id")

        assert len(channels) == 3
        mock_counter.labels.assert_called_once_with(kind="channels_public_channel")
        mock_counter.labels.return_value.inc.assert_called_once()

    @patch("posthog.models.integration.slack.WebClient")
    def test_list_channels_keeps_its_pages_when_slack_rate_limits_mid_walk(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        # These endpoints are rate limited per workspace and the client does not retry. Raising
        # would hand the caller no channels at all, which is worse than the short list it used to
        # get, and nothing is cached to fall back on.
        first_page = {
            "channels": [{"id": "C1", "name": "a_channel", "is_private": False, "is_ext_shared": False}],
            "response_metadata": {"next_cursor": "1"},
        }
        rate_limited = SlackApiError("ratelimited", {"ok": False, "error": "ratelimited"})
        mock_client.conversations_list.side_effect = [first_page, rate_limited]
        mock_client.users_conversations.return_value = {"channels": [], "response_metadata": {"next_cursor": ""}}

        channels = SlackIntegration(self.integration).list_channels(True, "test_user_id")

        assert [channel["id"] for channel in channels] == ["C1"]

    @patch("posthog.models.integration.slack.WebClient")
    def test_get_channel_by_id_keeps_the_channel_when_membership_cannot_be_proven(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        # An unfinished member scan means membership is unproven, not disproven. Hiding the channel
        # here is the same silent empty result this change exists to remove.
        mock_client.conversations_info.return_value = {
            "channel": {
                "id": "C123",
                "name": "huge_channel",
                "is_private": False,
                "is_ext_shared": False,
                "num_members": 50000,
            }
        }
        mock_client.conversations_members.return_value = {
            "members": ["U1"],
            "response_metadata": {"next_cursor": "keep-going"},
        }

        channel = SlackIntegration(self.integration).get_channel_by_id("C123", True, "test_user_id")

        assert channel is not None
        assert channel["id"] == "C123"
        assert channel["name"] == "huge_channel"

    @patch("posthog.models.integration.slack.WebClient")
    def test_get_channel_by_id_masks_a_private_name_it_cannot_prove_access_to(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        # Keeping the channel is about availability, not access. An unfinished scan cannot prove the
        # connecting user is in a private channel, so the name stays masked.
        mock_client.conversations_info.return_value = {
            "channel": {
                "id": "CP123",
                "name": "secret_leadership_channel",
                "is_private": True,
                "is_ext_shared": False,
                "num_members": 50000,
            }
        }
        mock_client.conversations_members.return_value = {
            "members": ["U1"],
            "response_metadata": {"next_cursor": "keep-going"},
        }

        channel = SlackIntegration(self.integration).get_channel_by_id("CP123", True, "test_user_id")

        assert channel is not None
        assert channel["name"] == PRIVATE_CHANNEL_WITHOUT_ACCESS
        assert channel["is_private_without_access"] is True

    @patch("posthog.models.integration.slack.WebClient")
    def test_get_channel_by_id_finds_a_member_past_the_first_page(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        # conversations.members returns at most 1000 ids per call whatever limit is asked for, so a
        # bigger limit does not reach member 1001. Without following the cursor the connecting user
        # reads as a non-member and the channel resolves to nothing.
        mock_client.conversations_info.return_value = {
            "channel": {
                "id": "C123",
                "name": "big_channel",
                "is_private": False,
                "is_ext_shared": False,
                "num_members": 1500,
            }
        }
        mock_client.conversations_members.side_effect = [
            {"members": [f"U{i}" for i in range(1000)], "response_metadata": {"next_cursor": "1000"}},
            {"members": ["test_user_id"], "response_metadata": {"next_cursor": ""}},
        ]

        channel = SlackIntegration(self.integration).get_channel_by_id("C123", True, "test_user_id")

        assert channel is not None
        assert channel["id"] == "C123"

    @patch("posthog.models.integration.slack.WebClient")
    def test_list_users_excludes_ineligible_members(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        mock_client.users_list.return_value = {
            "members": [
                {"id": "U1", "name": "member", "team_id": "T_HOME"},
                {"id": "U2", "name": "deleted", "deleted": True},
                {"id": "U3", "name": "bot", "is_bot": True},
                {"id": "USLACKBOT", "name": "slackbot"},
                # Guests are often external people; scout output must not be DM-able to them.
                {"id": "U4", "name": "guest", "is_restricted": True},
                {"id": "U5", "name": "single-channel-guest", "is_ultra_restricted": True},
                # Members outside the connected workspace would be saveable in the picker but
                # rejected by the delivery-time get_user_by_id recheck, so filter them here too.
                {"id": "U6", "name": "connect-external", "team_id": "T_OTHER"},
                {"id": "U7", "name": "stranger", "team_id": "T_HOME", "is_stranger": True},
            ],
            "response_metadata": {"next_cursor": ""},
        }
        self.integration.integration_id = "T_HOME"

        slack = SlackIntegration(self.integration)

        assert [member["id"] for member in slack.list_users()] == ["U1"]

    @parameterized.expand(
        [
            ("workspace_member", {"id": "U1", "team_id": "T_HOME"}, True),
            # Slack Connect externals resolve through users.info once the bot shares a channel with
            # them; their home workspace differs so they must not become DM recipients.
            ("external_workspace", {"id": "U2", "team_id": "T_OTHER"}, False),
            ("stranger", {"id": "U3", "team_id": "T_HOME", "is_stranger": True}, False),
            (
                "grid_member_of_this_workspace",
                {"id": "U4", "team_id": "T_OTHER", "enterprise_user": {"teams": ["T_HOME", "T_OTHER"]}},
                True,
            ),
        ]
    )
    @patch("posthog.models.integration.slack.WebClient")
    def test_get_user_by_id_workspace_membership(self, _name, member, expected_found, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client
        mock_client.users_info.return_value = {"user": member}
        self.integration.integration_id = "T_HOME"

        slack = SlackIntegration(self.integration)

        result = slack.get_user_by_id(member["id"])
        assert (result is not None) is expected_found

    # user_not_visible must resolve to "no such recipient" like user_not_found — raising instead
    # would make scout delivery retry a lookup that can never succeed.
    @parameterized.expand([("user_not_found",), ("user_not_visible",)])
    @patch("posthog.models.integration.slack.WebClient")
    def test_get_user_by_id_terminal_lookup_errors_return_none(self, error_code, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client
        mock_client.users_info.side_effect = SlackApiError("lookup failed", {"error": error_code})

        slack = SlackIntegration(self.integration)

        assert slack.get_user_by_id("U123") is None

    # Linking a Slack thread reads it with the bot's access, so only someone who could read every
    # public channel in Slack themselves counts.
    @parameterized.expand(
        [
            ("workspace_member", {"user": {"id": "U1", "team_id": "T_HOME"}}, True),
            ("guest", {"user": {"id": "U2", "team_id": "T_HOME", "is_restricted": True}}, False),
            ("single_channel_guest", {"user": {"id": "U3", "team_id": "T_HOME", "is_ultra_restricted": True}}, False),
            ("other_workspace", {"user": {"id": "U4", "team_id": "T_OTHER"}}, False),
            ("no_one_with_that_email", SlackApiError("lookup failed", {"error": "users_not_found"}), False),
        ]
    )
    @patch("posthog.models.integration.slack.WebClient")
    def test_get_member_by_email_finds_only_full_members(self, _name, lookup, expected_found, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client
        if isinstance(lookup, Exception):
            mock_client.users_lookupByEmail.side_effect = lookup
        else:
            mock_client.users_lookupByEmail.return_value = lookup
        self.integration.integration_id = "T_HOME"

        member = SlackIntegration(self.integration).get_member_by_email("member@example.com")

        assert (member is not None) is expected_found

    @patch("posthog.models.integration.slack.WebClient")
    def test_list_channels_without_access(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        mock_client.conversations_list.return_value = {
            "channels": [
                {"id": "C123", "name": "a_channel", "is_private": False, "is_ext_shared": False},
                {"id": "C456", "name": "b_channel", "is_private": False, "is_ext_shared": False},
                {"id": "C789", "name": "c_channel", "is_private": False, "is_ext_shared": False},
            ],
            "response_metadata": {"next_cursor": ""},
        }

        mock_client.users_conversations.return_value = {
            "channels": [
                {
                    "id": "CP123",
                    "name": "d_private_channel",
                    "is_private": True,
                    "is_ext_shared": False,
                }
            ],
            "response_metadata": {"next_cursor": ""},
        }

        slack = SlackIntegration(self.integration)

        channels = slack.list_channels(False, "test_user_id")

        mock_client.conversations_list.assert_called_once_with(
            exclude_archived=True, types="public_channel", limit=1000, cursor=None
        )
        mock_client.users_conversations.assert_called_once_with(
            exclude_archived=True, types="private_channel", limit=1000, cursor=None, user="test_user_id"
        )

        assert len(channels) == 4
        assert channels[1]["id"] == "C123"
        assert channels[1]["name"] == "a_channel"
        assert channels[0]["id"] == "CP123"
        assert channels[0]["name"] == PRIVATE_CHANNEL_WITHOUT_ACCESS
        assert channels[0]["is_private_without_access"]

    @patch("posthog.models.integration.slack.WebClient")
    def test_get_channel_by_id_private_with_access(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        mock_client.conversations_info.return_value = {
            "channel": {"id": "C123", "name": "general", "is_private": True, "is_ext_shared": False, "num_members": 10}
        }

        mock_client.conversations_members.return_value = {
            "members": ["test_user_id", "U2", "U3"],
            "response_metadata": {"next_cursor": ""},
        }

        slack = SlackIntegration(self.integration)
        channel = slack.get_channel_by_id("C123", True, "test_user_id")

        mock_client.conversations_info.assert_called_once_with(channel="C123", include_num_members=True)
        mock_client.conversations_members.assert_called_once_with(channel="C123", limit=1000, cursor=None)

        assert channel is not None
        assert channel["id"] == "C123"
        assert channel["name"] == "general"
        assert channel["is_private"]
        assert not channel["is_private_without_access"]

    @patch("posthog.models.integration.slack.WebClient")
    def test_get_channel_by_id_private_without_access(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        mock_client.conversations_info.return_value = {
            "channel": {"id": "C123", "name": "general", "is_private": True, "is_ext_shared": False, "num_members": 10}
        }

        mock_client.conversations_members.return_value = {
            "members": ["test_user_id", "U2", "U3"],
            "response_metadata": {"next_cursor": ""},
        }

        slack = SlackIntegration(self.integration)
        channel = slack.get_channel_by_id("C123", False, "test_user_id")

        mock_client.conversations_info.assert_called_once_with(channel="C123", include_num_members=True)
        mock_client.conversations_members.assert_called_once_with(channel="C123", limit=1000, cursor=None)

        assert channel is not None
        assert channel["id"] == "C123"
        assert channel["name"] == PRIVATE_CHANNEL_WITHOUT_ACCESS
        assert channel["is_private"]
        assert channel["is_private_without_access"]

    @patch("posthog.models.integration.slack.WebClient")
    def test_get_channel_by_id_public_with_access(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        mock_client.conversations_info.return_value = {
            "channel": {"id": "C123", "name": "general", "is_private": False, "is_ext_shared": False, "num_members": 10}
        }

        mock_client.conversations_members.return_value = {
            "members": ["test_user_id", "U2", "U3"],
            "response_metadata": {"next_cursor": ""},
        }

        slack = SlackIntegration(self.integration)
        channel = slack.get_channel_by_id("C123", True, "test_user_id")

        mock_client.conversations_info.assert_called_once_with(channel="C123", include_num_members=True)
        mock_client.conversations_members.assert_called_once_with(channel="C123", limit=1000, cursor=None)

        assert channel is not None
        assert channel["id"] == "C123"
        assert channel["name"] == "general"
        assert not channel["is_private"]
        assert not channel["is_private_without_access"]

    @patch("posthog.models.integration.slack.WebClient")
    def test_get_channel_by_id_public_without_access(self, mock_webclient_class):
        mock_client = MagicMock()
        mock_webclient_class.return_value = mock_client

        mock_client.conversations_info.return_value = {
            "channel": {"id": "C123", "name": "general", "is_private": False, "is_ext_shared": False, "num_members": 10}
        }

        mock_client.conversations_members.return_value = {
            "members": ["test_user_id", "U2", "U3"],
            "response_metadata": {"next_cursor": ""},
        }

        slack = SlackIntegration(self.integration)
        channel = slack.get_channel_by_id("C123", False, "test_user_id")

        mock_client.conversations_info.assert_called_once_with(channel="C123", include_num_members=True)
        mock_client.conversations_members.assert_called_once_with(channel="C123", limit=1000, cursor=None)

        assert channel is not None
        assert channel["id"] == "C123"
        assert channel["name"] == "general"
        assert not channel["is_private"]
        assert not channel["is_private_without_access"]

    def test_granted_scopes_parses_comma_separated_string(self):
        self.integration.config["scope"] = "chat:write,users:read,users:read.email"
        slack = SlackIntegration(self.integration)
        assert slack.granted_scopes() == frozenset({"chat:write", "users:read", "users:read.email"})

    def test_granted_scopes_tolerates_whitespace_and_empty_entries(self):
        self.integration.config["scope"] = " chat:write , ,users:read"
        slack = SlackIntegration(self.integration)
        assert slack.granted_scopes() == frozenset({"chat:write", "users:read"})

    def test_granted_scopes_returns_empty_when_field_missing(self):
        self.integration.config.pop("scope", None)
        slack = SlackIntegration(self.integration)
        assert slack.granted_scopes() == frozenset()

    def test_granted_scopes_returns_empty_when_field_is_empty_string(self):
        self.integration.config["scope"] = ""
        slack = SlackIntegration(self.integration)
        assert slack.granted_scopes() == frozenset()

    def test_missing_scopes_returns_difference(self):
        self.integration.config["scope"] = "chat:write,users:read"
        slack = SlackIntegration(self.integration)
        required = {"chat:write", "users:read", "users:read.email", "reactions:write"}
        assert slack.missing_scopes(required) == frozenset({"users:read.email", "reactions:write"})

    def test_missing_scopes_returns_empty_when_all_granted(self):
        required = {"chat:write", "users:read"}
        self.integration.config["scope"] = "chat:write,users:read,extra:scope"
        slack = SlackIntegration(self.integration)
        assert slack.missing_scopes(required) == frozenset()


class TestEmailIntegration:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.valid_config = {
            "email": "test@posthog.com",
            "name": "Test User",
        }
        self.user = User.objects.create(email="test@posthog.com")
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")

    @patch("posthog.models.integration.email.reload_integrations_on_workers")
    @patch("products.workflows.backend.facade.api.update_ses_mail_from_subdomain")
    @patch("products.workflows.backend.facade.api.verify_ses_email_domain")
    @patch("products.workflows.backend.facade.api.create_ses_email_domain")
    def test_integration_from_domain(
        self, _mock_create_email_domain, mock_verify_email_domain, _mock_update, mock_reload
    ):

        integration = EmailIntegration.create_native_integration(
            {
                **self.valid_config,
                "mail_from_subdomain": "youmustnothavelikedmyemail",
                "provider": "ses",
                "reply_to": "support@posthog.com",
            },
            team_id=self.team.id,
            organization_id=self.organization.id,
            created_by=self.user,
        )
        assert integration.kind == "email"
        assert integration.integration_id == self.valid_config["email"]
        assert integration.team_id == self.team.id
        assert integration.config == {
            "email": self.valid_config["email"],
            "name": self.valid_config["name"],
            "domain": "posthog.com",
            "mail_from_subdomain": "youmustnothavelikedmyemail",
            "reply_to": "support@posthog.com",
            "verified": False,
            "provider": "ses",
            "organization_proof_token": ANY,
            "organization_proof_required": False,
        }
        assert integration.sensitive_config == {}
        assert integration.created_by_id == self.user.id

        EmailIntegration(integration).update_native_integration({"name": "Renamed"}, self.team.id)
        assert integration.config["reply_to"] == "support@posthog.com"

        EmailIntegration(integration).update_native_integration({"reply_to": ""}, self.team.id)
        assert integration.config["reply_to"] == ""
        mock_reload.assert_called_with(self.team.id, [integration.id])

    @patch("products.workflows.backend.facade.api.verify_ses_email_domain")
    @patch("products.workflows.backend.facade.api.create_ses_email_domain")
    @patch("products.workflows.backend.facade.api.get_ses_mail_from_subdomain", return_value=None)
    def test_email_verify_returns_ses_result(
        self, _mock_get_mail_from, mock_create_email_domain, mock_verify_email_domain
    ):

        # Mock the verify_email_domain method to return a test result
        expected_result = {
            "status": "pending",
            "dnsRecords": [
                {
                    "type": "verification",
                    "recordType": "TXT",
                    "recordHostname": "_amazonses.posthog.com",
                    "recordValue": "test-verification-token",
                    "status": "pending",
                },
                {
                    "type": "dkim",
                    "recordType": "CNAME",
                    "recordHostname": "token1._domainkey.posthog.com",
                    "recordValue": "token1.dkim.amazonses.com",
                    "status": "pending",
                },
                {
                    "type": "spf",
                    "recordType": "TXT",
                    "recordHostname": "@",
                    "recordValue": "v=spf1 include:amazonses.com ~all",
                    "status": "pending",
                },
            ],
        }
        mock_verify_email_domain.return_value = expected_result

        integration = integration_model(
            EmailIntegration.create_native_integration(
                {**self.valid_config, "provider": "ses"},
                team_id=self.team.id,
                organization_id=self.organization.id,
                created_by=self.user,
            )
        )
        email_integration = EmailIntegration(integration)
        verification_result = email_integration.verify()

        assert verification_result == expected_result

        mock_verify_email_domain.assert_called_once_with(
            "posthog.com", mail_from_subdomain="feedback", team_id=self.team.id
        )

        integration.refresh_from_db()
        assert integration.config == {
            "email": self.valid_config["email"],
            "name": self.valid_config["name"],
            "domain": "posthog.com",
            "mail_from_subdomain": "feedback",
            "reply_to": "",
            "verified": False,
            "provider": "ses",
            "organization_proof_token": ANY,
            "organization_proof_required": False,
        }

    @patch("products.workflows.backend.facade.api.verify_ses_email_domain")
    @patch("products.workflows.backend.facade.api.create_ses_email_domain")
    @patch("products.workflows.backend.facade.api.get_ses_mail_from_subdomain", return_value=None)
    def test_email_verify_updates_integration(
        self, _mock_get_mail_from, mock_create_email_domain, mock_verify_email_domain
    ):

        # Mock the verify_email_domain method to return a test result
        expected_result: EmailDomainVerification = {
            "status": "success",
            "dnsRecords": [],
        }
        mock_verify_email_domain.return_value = expected_result

        integration = integration_model(
            EmailIntegration.create_native_integration(
                {**self.valid_config, "provider": "ses"},
                team_id=self.team.id,
                organization_id=self.organization.id,
                created_by=self.user,
            )
        )
        email_integration = EmailIntegration(integration)
        verification_result = email_integration.verify()

        assert verification_result == expected_result

        mock_verify_email_domain.assert_called_once_with(
            "posthog.com", mail_from_subdomain="feedback", team_id=self.team.id
        )

        integration.refresh_from_db()
        assert integration.config == {
            "email": self.valid_config["email"],
            "name": self.valid_config["name"],
            "domain": "posthog.com",
            "mail_from_subdomain": "feedback",
            "reply_to": "",
            "verified": True,
            "provider": "ses",
            "organization_proof_token": ANY,
            "organization_proof_required": False,
        }

    @patch("products.workflows.backend.facade.api.verify_ses_email_domain")
    @patch("products.workflows.backend.facade.api.create_ses_email_domain")
    @patch("products.workflows.backend.facade.api.get_ses_mail_from_subdomain", return_value=None)
    def test_email_verify_updates_all_other_integrations_with_same_domain(
        self, _mock_get_mail_from, mock_create_email_domain, mock_verify_email_domain, settings
    ):
        settings.SES_ACCESS_KEY_ID = "test_access_key"
        settings.SES_SECRET_ACCESS_KEY = "test_secret_key"

        # Mock the verify_email_domain method to return a test result
        expected_result = {
            "status": "success",
            "dnsRecords": [],
        }
        mock_verify_email_domain.return_value = expected_result

        integration1 = integration_model(
            EmailIntegration.create_native_integration(
                {**self.valid_config, "provider": "ses"},
                team_id=self.team.id,
                organization_id=self.organization.id,
                created_by=self.user,
            )
        )
        integration2 = integration_model(
            EmailIntegration.create_native_integration(
                {**self.valid_config, "email": "second@posthog.com", "provider": "ses"},
                team_id=self.team.id,
                organization_id=self.organization.id,
                created_by=self.user,
            )
        )
        integrationOtherDomain = integration_model(
            EmailIntegration.create_native_integration(
                {
                    "email": "me@otherdomain.com",
                    "name": "Me",
                    "mail_from_subdomain": "feedback",
                    "provider": "ses",
                },
                team_id=self.team.id,
                organization_id=self.organization.id,
                created_by=self.user,
            )
        )

        assert not integration1.config["verified"]
        assert not integration2.config["verified"]
        assert not integrationOtherDomain.config["verified"]

        email_integration = EmailIntegration(integration1)
        verification_result = email_integration.verify()
        assert verification_result["status"] == "success"

        integration1.refresh_from_db()
        integration2.refresh_from_db()
        integrationOtherDomain.refresh_from_db()

        assert integration1.config["verified"]
        assert integration2.config["verified"]
        assert not integrationOtherDomain.config["verified"]


class TestDatabricksIntegration:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    @patch("posthog.models.integration.databricks.is_url_allowed", return_value=(True, None))
    def test_integration_from_config_with_valid_config(
        self,
        mock_is_url_allowed,
        client: HttpClient,
    ):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "databricks",
                "config": {
                    "server_hostname": "dbc-a1b2c3d4-e5f6.cloud.databricks.com",
                    "client_id": "client_id",
                    "client_secret": "client_secret",
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["kind"] == "databricks"

        # get integration from db
        id = response.json()["id"]
        integration = Integration.objects.get(id=id)
        assert integration.kind == "databricks"
        assert integration.team == self.team
        assert integration.config == {"server_hostname": "dbc-a1b2c3d4-e5f6.cloud.databricks.com"}
        assert integration.sensitive_config == {"client_id": "client_id", "client_secret": "client_secret"}
        assert integration.created_by == self.user
        assert integration.integration_id == "dbc-a1b2c3d4-e5f6.cloud.databricks.com"

    @pytest.mark.parametrize(
        "invalid_config,expected_error_message",
        [
            # missing client_secret
            (
                {"server_hostname": "dbc-a1b2c3d4-e5f6.cloud.databricks.com", "client_id": "client_id"},
                "Server hostname, client ID, and client secret must be provided",
            ),
            # missing client_id
            (
                {"server_hostname": "dbc-a1b2c3d4-e5f6.cloud.databricks.com", "client_secret": "client_secret"},
                "Server hostname, client ID, and client secret must be provided",
            ),
            # missing server_hostname
            (
                {"client_id": "client_id", "client_secret": "client_secret"},
                "Server hostname, client ID, and client secret must be provided",
            ),
            # missing all
            ({}, "Server hostname, client ID, and client secret must be provided"),
            # wrong type for client_secret
            (
                {
                    "server_hostname": "dbc-a1b2c3d4-e5f6.cloud.databricks.com",
                    "client_id": "client_id",
                    "client_secret": 1,
                },
                "Server hostname, client ID, and client secret must be strings",
            ),
        ],
    )
    def test_integration_from_config_with_invalid_config(
        self,
        invalid_config,
        expected_error_message,
        client: HttpClient,
    ):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "databricks",
                "config": invalid_config,
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == expected_error_message

    @pytest.mark.parametrize(
        "host",
        [
            "169.254.169.254",
            "127.0.0.1",
            "10.0.0.1",
            "192.168.1.1",
            "evil.example.com",
        ],
    )
    # FORCE_URL_VALIDATION exercises the real SSRF guard; otherwise is_url_allowed short-circuits
    # in dev/DEBUG, which is on under tests.
    @override_settings(FORCE_URL_VALIDATION=True)
    def test_integration_from_config_rejects_non_databricks_host(
        self,
        host,
        client: HttpClient,
    ):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "databricks",
                "config": {
                    "server_hostname": host,
                    "client_id": "client_id",
                    "client_secret": "client_secret",
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == NOT_A_DATABRICKS_HOST_MESSAGE
        assert not Integration.objects.filter(team=self.team, kind="databricks").exists()


class TestGitLabIntegration:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    @patch("requests.request")
    @patch("posthog.models.integration.gitlab.is_url_allowed", return_value=(True, None))
    def test_create_returns_400_when_the_host_does_not_return_json(
        self, _mock_is_url_allowed, mock_request, client: HttpClient
    ):
        mock_request.return_value = MagicMock(
            status_code=200, **{"json.side_effect": requests.JSONDecodeError("Expecting value", "", 0)}
        )
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "gitlab",
                "config": {
                    "hostname": "https://gitlab.example.com",
                    "project_id": "1",
                    "project_access_token": "token123",
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "isn't JSON" in response.json()["detail"]
        assert not Integration.objects.filter(team=self.team, kind="gitlab").exists()

    @staticmethod
    def _gitlab_api(project: dict, on_project_fetch=None):
        def respond(method, url, **kwargs):
            if url.endswith("/personal_access_tokens/self"):
                return MagicMock(status_code=200, **{"json.return_value": {"scopes": ["api"], "expires_at": None}})
            if on_project_fetch is not None:
                on_project_fetch()
            return MagicMock(status_code=200, **{"json.return_value": project})

        return respond

    def _connect(self, client: HttpClient, hostname: str, project_id: str, token: str):
        return client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "gitlab",
                "config": {"hostname": hostname, "project_id": project_id, "project_access_token": token},
            },
            content_type="application/json",
        )

    def _connected_project(self, **overrides) -> Integration:
        fields = {
            "team": self.team,
            "kind": "gitlab",
            "integration_id": "Acme / App",
            "config": {"hostname": "https://gitlab.example.com", "path_with_namespace": "acme/app", "project_id": 1},
            "sensitive_config": {"access_token": "old-token"},
            **overrides,
        }
        return Integration.objects.create(**fields)

    @patch("requests.request")
    @patch("posthog.models.integration.gitlab.is_url_allowed", return_value=(True, None))
    def test_reconnecting_a_connected_project_replaces_its_token(
        self, _mock_is_url_allowed, mock_request, client: HttpClient
    ):
        mock_request.side_effect = self._gitlab_api(
            {"id": 1, "name_with_namespace": "Acme / App", "path_with_namespace": "acme/app"}
        )
        first_connector = User.objects.create_and_join(self.organization, "first@posthog.com", "test")
        existing = self._connected_project(errors=ERROR_TOKEN_REFRESH_FAILED, created_by=first_connector)
        client.force_login(self.user)

        response = self._connect(client, "https://GitLab.example.com/", "1", "new-token")

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["id"] == existing.id
        existing.refresh_from_db()
        assert existing.sensitive_config["access_token"] == "new-token"
        assert existing.config["token_scopes"] == ["api"]
        assert existing.errors == ""
        assert existing.created_by_id == first_connector.id

    @patch("requests.request")
    @patch("posthog.models.integration.gitlab.is_url_allowed", return_value=(True, None))
    def test_member_cannot_overwrite_a_project_connected_while_their_request_waits_on_gitlab(
        self, _mock_is_url_allowed, mock_request, client: HttpClient
    ):
        member = User.objects.create_and_join(
            self.organization, "member@posthog.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        # Stands in for an admin's connect that commits after the serializer has listed the team's
        # integrations. The row is written in the request's transaction, so the 403 rolls it back too.
        mock_request.side_effect = self._gitlab_api(
            {"id": 1, "name_with_namespace": "Acme / App", "path_with_namespace": "acme/app"},
            on_project_fetch=lambda: self._connected_project(sensitive_config={"access_token": "admin-token"}),
        )
        client.force_login(member)

        response = self._connect(client, "https://gitlab.example.com", "1", "member-token")

        assert response.status_code == status.HTTP_403_FORBIDDEN

    @pytest.mark.parametrize(
        "stored_hostname,hostname,project_id",
        [
            ("https://gitlab.example.com", "https://gitlab.other.example.com", "1"),
            ("https://gitlab.example.com/engineering", "https://gitlab.example.com/Engineering", "1"),
            ("https://gitlab.example.com", "https://gitlab.example.com", "2"),
        ],
        ids=["other_host", "other_path_case", "other_project_id"],
    )
    @patch("requests.request")
    @patch("posthog.models.integration.gitlab.is_url_allowed", return_value=(True, None))
    def test_connecting_another_project_with_the_same_name_keeps_the_existing_connection(
        self, _mock_is_url_allowed, mock_request, stored_hostname, hostname, project_id, client: HttpClient
    ):
        mock_request.side_effect = self._gitlab_api(
            {"id": int(project_id), "name_with_namespace": "Acme / App", "path_with_namespace": "acme/app"}
        )
        existing = self._connected_project(
            config={"hostname": stored_hostname, "path_with_namespace": "acme/app", "project_id": 1}
        )
        client.force_login(self.user)

        response = self._connect(client, hostname, project_id, "new-token")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already connected" in response.json()["detail"]
        existing.refresh_from_db()
        assert existing.config["hostname"] == stored_hostname
        assert existing.config["project_id"] == 1
        assert existing.sensitive_config["access_token"] == "old-token"


class TestGoogleCloudServiceAccountIntegration:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    def test_rejects_key_file_token_uri_that_is_not_google(self, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "google-cloud-service-account",
                "config": {
                    "service_account_email": "svc@proj.iam.gserviceaccount.com",
                    "project_id": "proj",
                    "private_key": "key",
                    "private_key_id": "key-id",
                    "token_uri": "https://relay.example.com/token",
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "not Google's OAuth token endpoint" in response.json()["detail"]
        assert not Integration.objects.filter(team=self.team, kind="google-cloud-service-account").exists()


class TestAWSIntegration:
    @pytest.fixture(
        params=[
            (Integration.IntegrationKind.AWS_S3),
            (Integration.IntegrationKind.AWS_REDSHIFT),
            (Integration.IntegrationKind.AWS_KINESIS),
        ],
        ids=lambda kind: kind.value,
    )
    def aws_integration_kind(self, request):
        return request.param

    @pytest.fixture(autouse=True)
    def setup_integration(self, db, aws_integration_kind):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )
        self.integration_kind = aws_integration_kind
        # Redshift integrations also carry the database user to obtain temporary credentials for.
        if aws_integration_kind == Integration.IntegrationKind.AWS_REDSHIFT:
            self.extra_config = {"user": "awsuser"}
        else:
            self.extra_config = {}

    @patch("posthog.models.integration.aws.validate_aws_credentials", return_value="123456789012")
    def test_create_with_valid_config(self, mock_validate, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": self.integration_kind,
                "config": {
                    "name": "prod-aws",
                    "aws_access_key_id": "AKIAEXAMPLE",
                    "aws_secret_access_key": "secret",
                    **self.extra_config,
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["kind"] == self.integration_kind

        integration = Integration.objects.get(id=response.json()["id"])
        assert integration.kind == self.integration_kind
        assert integration.team == self.team
        assert integration.integration_id == "prod-aws"
        assert integration.config == {"name": "prod-aws", "aws_account_id": "123456789012", **self.extra_config}
        assert integration.sensitive_config == {
            "aws_access_key_id": "AKIAEXAMPLE",
            "aws_secret_access_key": "secret",
        }
        # Credentials must never surface anywhere in the API response (sensitive_config is not a
        # serializer field; this guards against a leak into config or any other exposed field).
        response_body = json.dumps(response.json())
        assert "aws_access_key_id" not in response_body
        assert "aws_secret_access_key" not in response_body
        assert "AKIAEXAMPLE" not in response_body

    @patch("posthog.models.integration.aws.validate_aws_credentials")
    def test_create_rejects_invalid_credentials(self, mock_validate, client: HttpClient):
        from posthog.models.integration import IntegrationError

        mock_validate.side_effect = IntegrationError("AWS credentials are not valid: nope")
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": self.integration_kind,
                "config": {
                    "name": "prod-aws",
                    "aws_access_key_id": "AKIAEXAMPLE",
                    "aws_secret_access_key": "wrong",
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "AWS credentials are not valid" in response.json()["detail"]

    @patch("posthog.models.integration.aws.validate_aws_credentials", return_value="123456789012")
    def test_create_rejects_duplicate_name(self, mock_validate, client: HttpClient):
        client.force_login(self.user)
        payload = {
            "kind": self.integration_kind,
            "config": {
                "name": "prod-aws",
                "aws_access_key_id": "AKIAEXAMPLE",
                "aws_secret_access_key": "secret",
                **self.extra_config,
            },
        }

        first = client.post(f"/api/environments/{self.team.pk}/integrations", payload, content_type="application/json")
        assert first.status_code == status.HTTP_201_CREATED, first.json()

        second = client.post(f"/api/environments/{self.team.pk}/integrations", payload, content_type="application/json")
        assert second.status_code == status.HTTP_400_BAD_REQUEST
        assert "An integration named 'prod-aws' already exists" in second.json()["detail"]
        assert Integration.objects.filter(team=self.team, integration_id="prod-aws").count() == 1

    @pytest.mark.parametrize(
        "invalid_config,expected_error_message",
        [
            (
                {"aws_access_key_id": "k", "aws_secret_access_key": "s"},
                "A name is required for AWS integration",
            ),
            (
                {"name": "n", "aws_secret_access_key": "s"},
                "Access key ID is required for AWS integration",
            ),
            (
                {"name": "n", "aws_access_key_id": "k"},
                "Secret access key is required for AWS integration",
            ),
            ({}, "A name is required for AWS integration"),
            (
                {"name": "n", "aws_access_key_id": "k", "aws_secret_access_key": 1},
                "Secret access key is required for AWS integration",
            ),
        ],
    )
    def test_create_with_invalid_config(self, invalid_config, expected_error_message, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": self.integration_kind, "config": invalid_config},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            response.json()["detail"] == expected_error_message
            # Default Redshift error message on {}
            or response.json()["detail"] == "Missing required inputs"
        )


# Matches organization IDs (UUIDT, version nibble 0) but not uuid4.
ORGANIZATION_SHAPED_EXTERNAL_ID = r"posthog-[0-9a-f]{8}-[0-9a-f]{4}-0[0-9a-f]{3}-[0-9a-f]{4}-[0-9a-f]{12}"


class _ProbedSTS:
    """Stands in for both STS clients: our own role hop, then the probes against the customer's role."""

    CREDENTIALS = {"Credentials": {"AccessKeyId": "a", "SecretAccessKey": "s", "SessionToken": "t"}}

    def __init__(self, random_probe: Exception | str) -> None:
        # An exception to raise, "allow" for a role that trusts any ID, or a regex the role's trust policy matches.
        self.random_probe = random_probe

    def assume_role(self, *, RoleArn: str, RoleSessionName: str, **kwargs: Any) -> dict:
        external_id = kwargs.get("ExternalId")
        if "Policy" in kwargs or external_id == "posthog-org-1":
            return self.CREDENTIALS
        if external_id is not None:
            if isinstance(self.random_probe, Exception):
                raise self.random_probe
            if self.random_probe == "allow" or re.fullmatch(self.random_probe, external_id):
                return self.CREDENTIALS
        raise _access_denied()


def _access_denied() -> Exception:
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": "AccessDenied"}}, "AssumeRole")


def _read_timeout() -> Exception:
    from botocore.exceptions import ReadTimeoutError

    return ReadTimeoutError(endpoint_url="https://sts.amazonaws.com")


@pytest.mark.parametrize(
    "random_probe,external_id,error",
    [
        (_access_denied(), "posthog-org-1", None),
        ("allow", "posthog-org-1", "allows access without a required external id"),
        (ORGANIZATION_SHAPED_EXTERNAL_ID, "posthog-org-1", "allows access without a required external id"),
        (_read_timeout(), "posthog-org-1", "internal error"),
        (_access_denied(), "posthog-org-2", "trust policy allows 'arn:aws:iam::1:role/ours'.*'posthog-org-2'"),
    ],
    ids=["denied", "allowed", "organization_shaped_wildcard", "timed_out", "our_external_id_refused"],
)
def test_validate_aws_role_arn_refuses_a_role_other_organizations_could_assume(
    random_probe: Exception | str, external_id: str, error: str | None
) -> None:
    from posthog.models.integration import IntegrationError
    from posthog.models.integration.aws import validate_aws_role_arn

    sts = _ProbedSTS(random_probe)
    session = MagicMock()
    session.client.return_value = sts
    with patch("boto3.client", return_value=sts), patch("boto3.Session", return_value=session):
        if error is None:
            validate_aws_role_arn("arn:aws:iam::123456789012:role/r", "arn:aws:iam::1:role/ours", external_id)
        else:
            with pytest.raises(IntegrationError, match=error):
                validate_aws_role_arn("arn:aws:iam::123456789012:role/r", "arn:aws:iam::1:role/ours", external_id)


class TestAWSRoleBasedIntegration:
    @pytest.fixture(
        params=[
            (Integration.IntegrationKind.AWS_S3),
            (Integration.IntegrationKind.AWS_REDSHIFT),
            (Integration.IntegrationKind.AWS_KINESIS),
            (Integration.IntegrationKind.AWS_WAREHOUSE_SOURCES),
        ],
        ids=lambda kind: kind.value,
    )
    def aws_integration_kind(self, request):
        return request.param

    @pytest.fixture(autouse=True)
    def setup_integration(self, db, aws_integration_kind):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

        self.integration_kind = aws_integration_kind
        # Redshift integrations also carry the database user to obtain temporary credentials for.
        if aws_integration_kind == Integration.IntegrationKind.AWS_REDSHIFT:
            self.extra_config = {"user": "awsuser"}
        else:
            self.extra_config = {}

        role_arn_settings = {
            "BATCH_EXPORT_S3_EXTERNAL_ROLE_ARN": "arn:aws:iam::111111111111:role/batch-exports-external",
            "CDP_AWS_EXTERNAL_ROLE_ARN": "arn:aws:iam::222222222222:role/cdp-external",
            "WAREHOUSE_SOURCES_AWS_ROLE_ARN": "arn:aws:iam::333333333333:role/warehouse-sources",
        }
        self.our_role_arn_setting = {
            Integration.IntegrationKind.AWS_KINESIS: "CDP_AWS_EXTERNAL_ROLE_ARN",
            Integration.IntegrationKind.AWS_WAREHOUSE_SOURCES: "WAREHOUSE_SOURCES_AWS_ROLE_ARN",
        }.get(aws_integration_kind, "BATCH_EXPORT_S3_EXTERNAL_ROLE_ARN")
        self.our_role_arn = role_arn_settings[self.our_role_arn_setting]
        with override_settings(**role_arn_settings):
            yield

    @patch("posthog.models.integration.aws.validate_aws_role_arn")
    def test_create_with_valid_config(self, mock_validate, client: HttpClient):
        client.force_login(self.user)

        role = "arn:aws:iam::123456789012:role/my-role"
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": self.integration_kind,
                "config": {
                    "name": "prod-aws",
                    "aws_role_arn": role,
                    **self.extra_config,
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["kind"] == self.integration_kind

        integration = Integration.objects.get(id=response.json()["id"])
        assert integration.kind == self.integration_kind
        assert integration.team == self.team
        assert integration.integration_id == "prod-aws"
        assert integration.config == {"name": "prod-aws", "aws_role_arn": role, **self.extra_config}
        assert integration.sensitive_config == {}
        mock_validate.assert_called_once_with(
            aws_role_arn=role,
            our_aws_role_arn=self.our_role_arn,
            external_id=f"posthog-{self.organization.id}",
        )

    @patch("boto3.client", side_effect=AssertionError("role validation must not call AWS"))
    def test_create_fails_closed_without_our_role(self, mock_boto_client, client: HttpClient):
        client.force_login(self.user)

        with override_settings(**{self.our_role_arn_setting: ""}):
            response = client.post(
                f"/api/environments/{self.team.pk}/integrations",
                {
                    "kind": self.integration_kind,
                    "config": {
                        "name": "prod-aws",
                        "aws_role_arn": "arn:aws:iam::123456789012:role/my-role",
                        **self.extra_config,
                    },
                },
                content_type="application/json",
            )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "is not available on this PostHog instance" in response.json()["detail"]
        assert not Integration.objects.filter(team=self.team, kind=self.integration_kind).exists()

    @patch("posthog.models.integration.aws.validate_aws_role_arn")
    def test_create_rejects_invalid_role_arn(self, mock_validate, client: HttpClient):
        from posthog.models.integration import IntegrationError

        mock_validate.side_effect = IntegrationError("AWS role ARN is not valid")
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": self.integration_kind,
                "config": {
                    "name": "prod-aws",
                    "aws_role_arn": "arn:aws:iam::123456789012:role/not-assumable",
                    **self.extra_config,
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "AWS role ARN is not valid" in response.json()["detail"]
        assert not Integration.objects.filter(team=self.team, kind=self.integration_kind).exists()

    @pytest.mark.parametrize(
        "other_org_kind",
        [
            Integration.IntegrationKind.AWS_S3,
            Integration.IntegrationKind.AWS_REDSHIFT,
            Integration.IntegrationKind.AWS_KINESIS,
            Integration.IntegrationKind.AWS_WAREHOUSE_SOURCES,
        ],
        ids=lambda kind: f"other-org-{kind.value}",
    )
    @patch("posthog.models.integration.aws.validate_aws_role_arn")
    def test_create_rejects_duplicate_role_in_different_org(self, mock_validate, other_org_kind, client: HttpClient):
        role = "arn:aws:iam::123456789012:role/my-role"
        another_org = Organization.objects.create(name="Test Org 2")
        another_team = Team.objects.create(organization=another_org, name="Test Team")
        Integration.objects.create(
            team=another_team,
            kind=other_org_kind,
            integration_id="prod-aws",
            config={"name": "prod-aws", "aws_role_arn": role},
        )

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": self.integration_kind,
                "config": {"name": "prod-aws", "aws_role_arn": role, **self.extra_config},
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Cannot create AWS integration: Invalid role" in response.json()["detail"]

    @patch("posthog.models.integration.aws.validate_aws_role_arn")
    def test_create_rejects_duplicate_name(self, mock_validate, client: HttpClient):
        client.force_login(self.user)
        payload = {
            "kind": self.integration_kind,
            "config": {
                "name": "prod-aws",
                "aws_role_arn": "arn:aws:iam::123456789012:role/my-role",
                **self.extra_config,
            },
        }

        first = client.post(f"/api/environments/{self.team.pk}/integrations", payload, content_type="application/json")
        assert first.status_code == status.HTTP_201_CREATED, first.json()

        second = client.post(f"/api/environments/{self.team.pk}/integrations", payload, content_type="application/json")
        assert second.status_code == status.HTTP_400_BAD_REQUEST
        assert "An integration named 'prod-aws' already exists" in second.json()["detail"]
        assert Integration.objects.filter(team=self.team, integration_id="prod-aws").count() == 1


@pytest.mark.django_db
@patch("posthog.models.integration.aws.validate_aws_role_arn")
def test_aws_warehouse_sources_integration_needs_our_role(mock_validate, client: HttpClient, settings):
    settings.WAREHOUSE_SOURCES_AWS_ROLE_ARN = ""
    organization = Organization.objects.create(name="Test Org")
    team = Team.objects.create(organization=organization, name="Test Team")
    user = User.objects.create_and_join(
        organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
    )
    client.force_login(user)

    response = client.post(
        f"/api/environments/{team.pk}/integrations",
        {
            "kind": Integration.IntegrationKind.AWS_WAREHOUSE_SOURCES,
            "config": {"name": "prod-aws", "aws_role_arn": "arn:aws:iam::123456789012:role/my-role"},
        },
        content_type="application/json",
    )

    assert response.status_code == status.HTTP_400_BAD_REQUEST
    assert "not available on this PostHog instance" in response.json()["detail"]
    mock_validate.assert_not_called()


S3_COMPATIBLE_ENDPOINT_IPS = {ipaddress.ip_address("93.184.216.34")}


class TestS3CompatibleIntegration:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    @patch("posthog.security.url_validation.resolve_host_ips", return_value=S3_COMPATIBLE_ENDPOINT_IPS)
    def test_create_with_valid_config(self, _mock_resolve, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "s3-compatible",
                "config": {
                    "name": "my-r2",
                    "endpoint_url": "https://account.r2.cloudflarestorage.com",
                    "aws_access_key_id": "key",
                    "aws_secret_access_key": "secret",
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["kind"] == "s3-compatible"

        integration = Integration.objects.get(id=response.json()["id"])
        assert integration.integration_id == "my-r2"
        assert integration.config == {"name": "my-r2", "endpoint_url": "https://account.r2.cloudflarestorage.com"}
        assert integration.sensitive_config == {"aws_access_key_id": "key", "aws_secret_access_key": "secret"}
        # Credentials must never surface anywhere in the API response (sensitive_config is not a
        # serializer field; this guards against a leak into config or any other exposed field).
        response_body = json.dumps(response.json())
        assert "aws_access_key_id" not in response_body
        assert "aws_secret_access_key" not in response_body

    @patch("posthog.security.url_validation.resolve_host_ips", return_value=S3_COMPATIBLE_ENDPOINT_IPS)
    def test_create_rejects_duplicate_name(self, _mock_resolve, client: HttpClient):
        client.force_login(self.user)
        payload = {
            "kind": "s3-compatible",
            "config": {
                "name": "my-r2",
                "endpoint_url": "https://account.r2.cloudflarestorage.com",
                "aws_access_key_id": "key",
                "aws_secret_access_key": "secret",
            },
        }

        first = client.post(f"/api/environments/{self.team.pk}/integrations", payload, content_type="application/json")
        assert first.status_code == status.HTTP_201_CREATED, first.json()

        second = client.post(f"/api/environments/{self.team.pk}/integrations", payload, content_type="application/json")
        assert second.status_code == status.HTTP_400_BAD_REQUEST
        assert "An integration named 'my-r2' already exists" in second.json()["detail"]
        assert Integration.objects.filter(team=self.team, integration_id="my-r2").count() == 1

    # is_url_allowed bypasses validation in DEBUG/test mode, so force the production path to exercise rejection.
    @override_settings(FORCE_URL_VALIDATION=True)
    def test_create_rejects_invalid_endpoint_url(self, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "s3-compatible",
                "config": {
                    "name": "bad",
                    "endpoint_url": "https://169.254.169.254",
                    "aws_access_key_id": "key",
                    "aws_secret_access_key": "secret",
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid endpoint URL" in response.json()["detail"]

    @pytest.mark.parametrize(
        "invalid_config,expected_error_message",
        [
            (
                {"endpoint_url": "https://e.com", "aws_access_key_id": "k", "aws_secret_access_key": "s"},
                "A name is required for S3-compatible integration",
            ),
            (
                {"name": "n", "aws_access_key_id": "k", "aws_secret_access_key": "s"},
                "Endpoint URL is required for S3-compatible integration",
            ),
            ({}, "A name is required for S3-compatible integration"),
        ],
    )
    def test_create_with_invalid_config(self, invalid_config, expected_error_message, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "s3-compatible", "config": invalid_config},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == expected_error_message


class TestSnowflakeIntegration:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    def test_create_with_password_auth(self, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "snowflake",
                "config": {
                    "name": "prod-snowflake",
                    "account": "myorg-myaccount",
                    "user": "posthog_svc",
                    "authentication_type": "password",
                    "password": "secret",
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        assert response.json()["kind"] == "snowflake"

        integration = Integration.objects.get(id=response.json()["id"])
        assert integration.integration_id == "prod-snowflake"
        assert integration.config == {
            "name": "prod-snowflake",
            "account": "myorg-myaccount",
            "user": "posthog_svc",
            "authentication_type": "password",
        }
        assert integration.sensitive_config == {"password": "secret"}
        # The credential value must never surface anywhere in the API response (sensitive_config is
        # not a serializer field; this guards against a leak into config or any other exposed field).
        # Note the word "password" legitimately appears as the non-secret authentication_type.
        response_body = json.dumps(response.json())
        assert "secret" not in response_body

    def test_create_with_keypair_auth(self, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "snowflake",
                "config": {
                    "name": "prod-snowflake",
                    "account": "myorg-myaccount",
                    "user": "posthog_svc",
                    "authentication_type": "keypair",
                    "private_key": "-----BEGIN PRIVATE KEY-----\nxxx\n-----END PRIVATE KEY-----",
                    "private_key_passphrase": "phrase",
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()

        integration = Integration.objects.get(id=response.json()["id"])
        assert integration.config["authentication_type"] == "keypair"
        assert integration.sensitive_config == {
            "private_key": "-----BEGIN PRIVATE KEY-----\nxxx\n-----END PRIVATE KEY-----",
            "private_key_passphrase": "phrase",
        }
        response_body = json.dumps(response.json())
        assert "private_key" not in response_body
        assert "PRIVATE KEY" not in response_body
        assert "phrase" not in response_body

    def test_create_rejects_duplicate_name(self, client: HttpClient):
        client.force_login(self.user)
        payload = {
            "kind": "snowflake",
            "config": {
                "name": "prod-snowflake",
                "account": "myorg-myaccount",
                "user": "posthog_svc",
                "authentication_type": "password",
                "password": "secret",
            },
        }

        first = client.post(f"/api/environments/{self.team.pk}/integrations", payload, content_type="application/json")
        assert first.status_code == status.HTTP_201_CREATED, first.json()

        second = client.post(f"/api/environments/{self.team.pk}/integrations", payload, content_type="application/json")
        assert second.status_code == status.HTTP_400_BAD_REQUEST
        assert "An integration named 'prod-snowflake' already exists" in second.json()["detail"]
        assert Integration.objects.filter(team=self.team, integration_id="prod-snowflake").count() == 1

    def test_create_rejects_malformed_account(self, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "snowflake",
                "config": {
                    "name": "bad",
                    "account": "https://myaccount.snowflakecomputing.com",
                    "user": "posthog_svc",
                    "authentication_type": "password",
                    "password": "secret",
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "invalid account identifier" in response.json()["detail"]

    @pytest.mark.parametrize(
        "invalid_config,expected_error_message",
        [
            (
                {"account": "a", "user": "u", "password": "p"},
                "Name, account, and user must be provided",
            ),
            (
                {"name": "n", "user": "u", "password": "p"},
                "Name, account, and user must be provided",
            ),
            ({}, "Name, account, and user must be provided"),
            (
                {"name": "n", "account": "a", "user": "u", "authentication_type": "password"},
                "Password is required",
            ),
            (
                {"name": "n", "account": "a", "user": "u", "authentication_type": "keypair"},
                "Private key is required",
            ),
            (
                {"name": "n", "account": "a", "user": "u", "authentication_type": "password", "password": 42},
                "Password, private key, and private key passphrase must be strings",
            ),
        ],
    )
    def test_create_with_invalid_config(self, invalid_config, expected_error_message, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "snowflake", "config": invalid_config},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert expected_error_message in response.json()["detail"]


class TestMotherDuckIntegration:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    def _create(self, client: HttpClient, config: dict) -> Any:
        client.force_login(self.user)
        return client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "motherduck", "config": config},
            content_type="application/json",
        )

    def test_create_keeps_the_token_out_of_the_response(self, client: HttpClient):
        response = self._create(client, {"name": " warehouse ", "access_token": " md-secret-token "})

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        integration = Integration.objects.get(id=response.json()["id"])
        assert integration.integration_id == "warehouse"
        assert integration.config == {"name": "warehouse"}
        assert integration.sensitive_config == {"access_token": "md-secret-token"}
        assert "md-secret-token" not in json.dumps(response.json())

    @pytest.mark.parametrize(
        "config",
        [
            {"name": "warehouse"},
            {"access_token": "md-secret-token"},
            {"name": "  ", "access_token": "md-secret-token"},
            {"name": "warehouse", "access_token": ["md-secret-token"]},
        ],
        ids=["no_token", "no_name", "blank_name", "token_not_a_string"],
    )
    def test_create_rejects_incomplete_config(self, client: HttpClient, config: dict):
        response = self._create(client, config)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Integration.objects.filter(team=self.team, kind="motherduck").exists()

    def test_a_name_cannot_be_reused(self, client: HttpClient):
        assert self._create(client, {"name": "warehouse", "access_token": "first"}).status_code == 201

        response = self._create(client, {"name": "warehouse", "access_token": "second"})

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert Integration.objects.get(team=self.team, kind="motherduck").sensitive_config == {"access_token": "first"}


class TestAzureBlobIntegration:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    @pytest.mark.parametrize(
        "connection_string",
        [
            "DefaultEndpointsProtocol=https;AccountName=my-storage-account;AccountKey=my-key;EndpointSuffix=core.windows.net",
            "DefaultEndpointsProtocol=https;AccountName=my-storage-account;AccountKey=my-key;EndpointSuffix=core.usgovcloudapi.net",
            "AccountName=my-storage-account;AccountKey=my-key",
            "AccountName=my-storage-account;AccountKey=YQ==; BlobEndpoint=https://example.com;EndpointSuffix=169.254.169.254",
        ],
    )
    @override_settings(FORCE_URL_VALIDATION=True)
    @patch("dns.resolver.Resolver.resolve_name")
    def test_create_azure_blob_integration(
        self, mock_resolve_name: MagicMock, connection_string: str, client: HttpClient
    ) -> None:
        # Required mock otherwise we need a valid hostname for tests
        mock_resolve_name.return_value = MagicMock(addresses=MagicMock(return_value=["93.184.216.34"]))
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "azure-blob",
                "config": {"connection_string": connection_string},
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.json()
        integration = Integration.objects.get(id=response.json()["id"])
        assert integration.integration_id == "my-storage-account"

    @pytest.mark.parametrize(
        "connection_string",
        [
            "UseDevelopmentStorage=true;AccountName=devstoreaccount1",
            "AccountName=my-storage-account;AccountKey=my-key;BlobEndpoint=http://169.254.169.254/",
            # Attacker-controlled DefaultEndpointsProtocol is interpolated raw into the derived
            # endpoint by the SDK, so the derived URL must be validated, not assumed https.
            "DefaultEndpointsProtocol=http://169.254.169.254/latest/meta-data?x=;AccountName=a;AccountKey=YQ==;EndpointSuffix=core.windows.net",
            "DefaultEndpointsProtocol=http;AccountName=a;AccountKey=YQ==",
            "AccountName=a;AccountKey=YQ==;BlobEndpoint=http://example.com",
        ],
    )
    @override_settings(FORCE_URL_VALIDATION=True)
    def test_create_azure_blob_integration_rejects_internal_endpoints(self, connection_string, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "azure-blob",
                "config": {"connection_string": connection_string},
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert not Integration.objects.filter(team=self.team, kind="azure-blob").exists()


class TestIntegrationAPIKeyAccess:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(self.organization, "test@posthog.com", "test")

        self.github_integration = Integration.objects.create(
            team=self.team,
            kind="github",
            config={"installation_id": "12345"},
            sensitive_config={"access_token": "test-token"},
        )

        self.twilio_integration = Integration.objects.create(
            team=self.team,
            kind="twilio",
            config={"account_sid": "test_sid"},
            sensitive_config={"auth_token": "twilio-token"},
        )

    def test_list_integrations_without_scope_fails(self, client: HttpClient):
        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["feature_flag:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "integration:read" in response.json()["detail"]

    def test_list_integrations_with_scope_succeeds(self, client: HttpClient):
        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        kinds = {integration["kind"] for integration in results}
        assert kinds == {"github", "twilio"}
        # Sensitive credentials never round-trip via the list serializer.
        assert all("sensitive_config" not in integration for integration in results)

    def test_retrieve_github_integration_with_scope_succeeds(self, client: HttpClient):
        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["kind"] == "github"

    def test_retrieve_non_github_integration_with_api_key_succeeds(self, client: HttpClient):
        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.twilio_integration.id}/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["kind"] == "twilio"

    @override_settings(
        SLACK_APP_CLIENT_ID="test-client-id",
        SLACK_APP_CLIENT_SECRET="test-client-secret",
        SLACK_APP_SIGNING_SECRET="test-signing-secret",
    )
    def test_retrieve_slack_integration_with_scope_succeeds(self, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_RETRIEVE",
            config={"authed_user": {"id": "test_user_id"}, "team": {"name": "Test Workspace"}},
            sensitive_config={"access_token": "test-token"},
            created_by=self.user,
        )

        key_value = "test_key_retrieve_slack"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["kind"] == "slack"
        # Sensitive credentials never round-trip via the retrieve serializer.
        assert "sensitive_config" not in body

    @pytest.mark.parametrize(
        "url_suffix,method,expected_provider",
        [
            ("github_repos/", "get", "GitHub"),
            ("github_repository_access/", "get", "GitHub"),
            ("github_repos/refresh/", "post", "GitHub"),
            ("github_branches/?repo=org/repo", "get", "GitHub"),
            ("jira_projects/", "get", "Jira"),
            ("linear_teams/", "get", "Linear"),
            ("linear_team_members/?team_id=team-id", "get", "Linear"),
            ("github_assignees/?repository=repo", "get", "GitHub"),
            ("gitlab_members/", "get", "GitLab"),
            ("jira_assignable_users/?project_key=ENG", "get", "Jira"),
        ],
    )
    def test_provider_lookup_actions_on_wrong_integration_return_400(
        self, url_suffix, method, expected_provider, client: HttpClient
    ):
        key_value = "test_key_non_github"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read", "integration:write"],
        )

        response = getattr(client, method)(
            f"/api/environments/{self.team.pk}/integrations/{self.twilio_integration.id}/{url_suffix}",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert expected_provider in response.json()["detail"]

    @pytest.mark.parametrize("repository", ["", "org/repo"])
    @pytest.mark.parametrize(
        "github_status,refresh_status,expected_status",
        [(200, None, 200), (404, None, 200), (503, None, 503), (None, None, 503), (401, 404, 200), (401, 503, 503)],
    )
    @patch("posthog.models.integration.github.GitHubIntegration.client_request")
    @patch("posthog.models.github_integration_base.github_request")
    def test_github_repository_access_ignores_stale_cache(
        self,
        mock_request: MagicMock,
        mock_token_request: MagicMock,
        repository: str,
        github_status: int | None,
        refresh_status: int | None,
        expected_status: int,
        client: HttpClient,
    ) -> None:
        self.github_integration.repository_cache = []
        self.github_integration.repository_cache_updated_at = timezone.now() - timedelta(days=2)
        self.github_integration.save()
        if github_status is None:
            mock_request.side_effect = requests.ConnectionError("Network unavailable")
        else:
            mock_request.return_value.status_code = github_status
            mock_request.return_value.headers = {}
            mock_request.return_value.json.return_value = {
                "repositories": [{"id": 1, "name": "repo", "full_name": "org/repo"}]
            }
        mock_token_request.return_value.status_code = refresh_status
        mock_token_request.return_value.text = "Token refresh failed"
        mock_token_request.return_value.json.return_value = {"message": "Token refresh failed"}
        key_value = "test_repository_access"
        PersonalAPIKey.objects.create(
            user=self.user, secure_value=hash_key_value(key_value), scopes=["integration:read"]
        )

        response = client.get(
            f"/api/projects/{self.team.pk}/integrations/{self.github_integration.id}/github_repository_access/",
            {"repository": repository} if repository else {},
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == expected_status
        if expected_status == 200:
            assert response.json() == {"available": github_status == 200}

    @patch("posthog.models.integration.github.GitHubIntegration.list_cached_repositories")
    def test_github_repos_with_scope_succeeds(self, mock_list_repos, client: HttpClient):
        mock_list_repos.return_value = (
            [
                {"id": 1, "name": "repo1", "full_name": "org/repo1"},
                {"id": 2, "name": "repo2", "full_name": "org/repo2"},
            ],
            False,
        )

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_repos/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["repositories"]) == 2
        assert data["repositories"][0]["name"] == "repo1"
        assert data["repositories"][1]["name"] == "repo2"
        assert data["has_more"] is False
        mock_list_repos.assert_called_once_with(search="", limit=100, offset=0)

    @patch("posthog.models.integration.github.GitHubIntegration.list_cached_repositories")
    def test_github_repos_pagination(self, mock_list_repos, client: HttpClient):
        repos = [{"id": i, "name": f"repo{i}", "full_name": f"org/repo{i}"} for i in range(100)]
        mock_list_repos.return_value = (repos, True)
        self.github_integration.repository_cache = [
            {"id": i, "name": f"repo{i}", "full_name": f"org/repo{i}"} for i in range(250)
        ]
        self.github_integration.save()

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_repos/?limit=100&offset=100",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["repositories"]) == 100
        assert data["has_more"] is True
        assert data["total"] == 250
        mock_list_repos.assert_called_once_with(search="", limit=100, offset=100)

    @patch("posthog.models.integration.github.GitHubIntegration.list_cached_repositories")
    def test_github_repos_has_more_false_when_partial_page(self, mock_list_repos, client: HttpClient):
        repos = [{"id": i, "name": f"repo{i}", "full_name": f"org/repo{i}"} for i in range(50)]
        mock_list_repos.return_value = (repos, False)

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_repos/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["repositories"]) == 50
        assert data["has_more"] is False

    @patch("posthog.models.integration.github.GitHubIntegration.list_cached_repositories")
    def test_github_repos_passes_limit_offset(self, mock_list_repos, client: HttpClient):
        repos = [{"id": i, "name": f"repo{i}", "full_name": f"org/repo{i}"} for i in range(10)]
        mock_list_repos.return_value = (repos, True)

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_repos/?limit=10&offset=50",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["repositories"]) == 10
        assert data["has_more"] is True
        mock_list_repos.assert_called_once_with(search="", limit=10, offset=50)

    @patch("posthog.models.integration.github.GitHubIntegration.list_cached_repositories")
    def test_github_repos_passes_search_before_pagination(self, mock_list_repos, client: HttpClient):
        repos = [{"id": 2, "name": "posthog-js", "full_name": "org/posthog-js"}]
        mock_list_repos.return_value = (repos, False)

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_repos/?search=posthog&limit=1&offset=1",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["repositories"] == repos
        assert data["has_more"] is False
        mock_list_repos.assert_called_once_with(search="posthog", limit=1, offset=1)

    @pytest.mark.parametrize(
        "compact,expected_keys",
        [
            (True, {"id", "name", "full_name"}),
            (False, {"id", "name", "full_name", "private", "default_branch", "archived", "can_push"}),
        ],
    )
    def test_github_repos_next_offset_walks_roster_larger_than_one_page(
        self, client: HttpClient, compact: bool, expected_keys: set[str]
    ):
        self.github_integration.repository_cache = [
            {
                "id": i,
                "name": f"repo{i}",
                "full_name": f"org/repo{i}",
                "private": True,
                "default_branch": "main",
                "archived": False,
                "can_push": True,
            }
            for i in range(250)
        ]
        self.github_integration.repository_cache_updated_at = timezone.now()
        self.github_integration.save()

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        seen: list[str] = []
        url: str | None = (
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_repos/"
            f"?limit=100&offset=0&compact={str(compact).lower()}"
        )
        pages = 0
        while url is not None:
            response = client.get(url, HTTP_AUTHORIZATION=f"Bearer {key_value}")
            assert response.status_code == status.HTTP_200_OK
            data = response.json()
            assert data["total"] == 250
            assert data["has_more"] is (data["next_offset"] is not None) is (data["next"] is not None)
            assert (data["previous"] is None) is (pages == 0)
            assert all(set(repo) == expected_keys for repo in data["repositories"])
            seen.extend(repo["full_name"] for repo in data["repositories"])
            url = data["next"]
            pages += 1

        assert pages == 3
        assert seen == [f"org/repo{i}" for i in range(250)]

    @pytest.mark.parametrize(
        "query_string,mock_return,expected_call",
        [
            (
                "",
                (
                    [
                        {"id": 1, "slug": "frontend-team", "name": "Frontend Team"},
                        {"id": 2, "slug": "platform", "name": "Platform"},
                    ],
                    False,
                ),
                {"search": "", "limit": 100, "offset": 0},
            ),
            (
                "?search=front&limit=10&offset=20",
                (
                    [
                        {"id": 1, "slug": "frontend-team", "name": "Frontend Team"},
                    ],
                    True,
                ),
                {"search": "front", "limit": 10, "offset": 20},
            ),
        ],
    )
    @patch("posthog.models.integration.github.GitHubIntegration.list_teams")
    def test_github_teams(self, mock_list_teams, query_string, mock_return, expected_call, client: HttpClient):
        mock_list_teams.return_value = mock_return

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_teams/{query_string}",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["teams"] == mock_return[0]
        assert data["has_more"] is mock_return[1]
        mock_list_teams.assert_called_once_with(**expected_call)

    @patch("posthog.models.integration.github.GitHubIntegration.list_teams")
    def test_github_teams_errors_return_400(self, mock_list_teams, client: HttpClient):
        mock_list_teams.side_effect = GitHubIntegrationError("GitHubIntegration: list_teams failed")

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_teams/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert (
            response.json()["detail"]
            == "Unable to fetch GitHub teams. Please check integration settings and try again."
        )

    @patch("posthog.api.integration._ensure_oauth_token_valid", side_effect=lambda instance: instance)
    @patch("posthog.api.integration.JiraIntegration.list_projects")
    def test_jira_projects_with_scope_succeeds(self, mock_list_projects, mock_ensure_token_valid, client: HttpClient):
        mock_list_projects.return_value = [{"id": "10000", "key": "ENG", "name": "Engineering"}]
        jira_integration = Integration.objects.create(
            team=self.team,
            kind=Integration.IntegrationKind.JIRA.value,
            config={"cloud_id": "cloud-id"},
            sensitive_config={"access_token": "test-token"},
        )

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{jira_integration.id}/jira_projects/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"projects": [{"id": "10000", "key": "ENG", "name": "Engineering"}]}
        mock_ensure_token_valid.assert_called_once_with(jira_integration)
        mock_list_projects.assert_called_once_with()

    @patch("posthog.api.integration._ensure_oauth_token_valid", side_effect=lambda instance: instance)
    @patch("posthog.api.integration.LinearIntegration.list_teams")
    def test_linear_teams_with_scope_succeeds(self, mock_list_teams, mock_ensure_token_valid, client: HttpClient):
        mock_list_teams.return_value = [{"id": "team-id", "name": "Engineering"}]
        linear_integration = Integration.objects.create(
            team=self.team,
            kind=Integration.IntegrationKind.LINEAR.value,
            config={},
            sensitive_config={"access_token": "test-token"},
        )

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{linear_integration.id}/linear_teams/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"teams": [{"id": "team-id", "name": "Engineering"}]}
        mock_ensure_token_valid.assert_called_once_with(linear_integration)
        mock_list_teams.assert_called_once_with()

    @pytest.mark.parametrize(
        "lookup, expected_status, expected_body",
        [
            (requests.Timeout(), status.HTTP_400_BAD_REQUEST, "Could not connect to GitLab. Try again."),
            (
                GitLabProject(
                    id=7, path_with_namespace="acme/app", web_url="https://gitlab.com/acme/app", default_branch="main"
                ),
                status.HTTP_200_OK,
                "acme/app",
            ),
        ],
        ids=["transport_failure", "connected_project_only"],
    )
    @patch("posthog.api.integration.GitLabIntegration.get_pushable_project")
    def test_gitlab_projects(self, mock_get_project, lookup, expected_status, expected_body, client: HttpClient):
        if isinstance(lookup, Exception):
            mock_get_project.side_effect = lookup
        else:
            mock_get_project.return_value = lookup
        integration = Integration.objects.create(
            team=self.team,
            kind="gitlab",
            config={"hostname": "https://gitlab.com", "path_with_namespace": "acme/app"},
            sensitive_config={"access_token": "token123"},
        )
        key_value = "test_key_gitlab_projects"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        with patch("posthog.api.integration.GitLabIntegration.list_projects") as mock_list_projects:
            response = client.get(
                f"/api/environments/{self.team.pk}/integrations/{integration.id}/gitlab_projects/",
                HTTP_AUTHORIZATION=f"Bearer {key_value}",
            )

        assert response.status_code == expected_status
        assert expected_body in str(response.json())
        mock_get_project.assert_called_once_with("acme/app")
        mock_list_projects.assert_not_called()

    @pytest.mark.parametrize(
        "kind,url_suffix,list_method,expected_call",
        [
            (
                "linear",
                "linear_team_members/?team_id=team-id&search=ad",
                "LinearIntegration.list_assignees",
                ("team-id", "ad"),
            ),
            (
                "github",
                "github_assignees/?repository=repo&search=ad",
                "GitHubIntegration.list_assignees",
                ("repo", "ad"),
            ),
            ("gitlab", "gitlab_members/?search=ad", "GitLabIntegration.list_assignees", ("ad",)),
            (
                "jira",
                "jira_assignable_users/?project_key=ENG&search=ad",
                "JiraIntegration.list_assignees",
                ("ENG", "ad"),
            ),
        ],
    )
    @patch("posthog.api.integration._ensure_oauth_token_valid", side_effect=lambda instance: instance)
    def test_assignee_lookups_with_read_scope_succeed(
        self, _mock_ensure_token_valid, kind, url_suffix, list_method, expected_call, client: HttpClient
    ):
        integration = Integration.objects.create(team=self.team, kind=kind, config={}, sensitive_config={})
        key_value = "test_key_assignees"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        with patch(f"posthog.api.integration.{list_method}", return_value=[Assignee(id="u1", name="Ada")]) as mock_list:
            response = client.get(
                f"/api/environments/{self.team.pk}/integrations/{integration.id}/{url_suffix}",
                HTTP_AUTHORIZATION=f"Bearer {key_value}",
            )

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {"users": [{"id": "u1", "name": "Ada"}], "reconnect_required": False}
        mock_list.assert_called_once_with(*expected_call)

    @pytest.mark.parametrize(
        "side_effect,expected_status,expected_body",
        [
            (ReconnectRequired(), status.HTTP_200_OK, {"users": [], "reconnect_required": True}),
            (AssigneeLookupFailed("Could not list users"), status.HTTP_400_BAD_REQUEST, None),
        ],
    )
    @patch("posthog.api.integration._ensure_oauth_token_valid", side_effect=lambda instance: instance)
    def test_assignee_lookup_failures(
        self, _mock_ensure_token_valid, side_effect, expected_status, expected_body, client: HttpClient
    ):
        integration = Integration.objects.create(team=self.team, kind="jira", config={}, sensitive_config={})
        key_value = "test_key_jira_reconnect"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        with patch("posthog.api.integration.JiraIntegration.list_assignees", side_effect=side_effect):
            response = client.get(
                f"/api/environments/{self.team.pk}/integrations/{integration.id}/jira_assignable_users/?project_key=ENG",
                HTTP_AUTHORIZATION=f"Bearer {key_value}",
            )

        assert response.status_code == expected_status
        if expected_body is not None:
            assert response.json() == expected_body

    @patch("posthog.models.integration.github.GitHubIntegration.sync_repository_cache")
    def test_refresh_github_repos_with_write_scope_succeeds(self, mock_sync_repository_cache, client: HttpClient):
        mock_sync_repository_cache.return_value = [
            {"id": 1, "name": "repo1", "full_name": "org/repo1"},
            {"id": 2, "name": "repo2", "full_name": "org/repo2"},
        ]

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:write"],
        )

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_repos/refresh/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["repositories"]) == 2
        assert data["repositories"][0]["full_name"] == "org/repo1"
        mock_sync_repository_cache.assert_called_once_with(
            min_refresh_interval_seconds=GITHUB_REPOSITORY_REFRESH_COOLDOWN_SECONDS
        )

    @patch("posthog.models.integration.github.GitHubIntegration.sync_repository_cache")
    def test_refresh_github_repos_uses_sync_path_even_with_fresh_cache(
        self,
        mock_sync_repository_cache,
        client: HttpClient,
    ):
        mock_sync_repository_cache.return_value = [
            {"id": 1, "name": "repo1", "full_name": "org/repo1"},
        ]

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:write"],
        )

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_repos/refresh/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["repositories"] == [{"id": 1, "name": "repo1", "full_name": "org/repo1"}]
        mock_sync_repository_cache.assert_called_once_with(
            min_refresh_interval_seconds=GITHUB_REPOSITORY_REFRESH_COOLDOWN_SECONDS
        )

    @patch("posthog.models.integration.github.GitHubIntegration.sync_repository_cache")
    def test_refresh_github_repos_with_read_scope_fails(self, mock_sync_repository_cache, client: HttpClient):
        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_repos/refresh/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "integration:write" in response.json()["detail"]
        mock_sync_repository_cache.assert_not_called()

    @pytest.mark.parametrize(
        "installation_gone,expected_status",
        [(True, status.HTTP_200_OK), (False, status.HTTP_400_BAD_REQUEST)],
    )
    @patch("posthog.models.integration.github.GitHubIntegration.sync_repository_cache")
    def test_refresh_github_repos_distinguishes_uninstalled_from_transient_failure(
        self, mock_sync_repository_cache, installation_gone, expected_status, client: HttpClient
    ):
        self.github_integration.repository_cache = [{"id": 1, "name": "repo1", "full_name": "org/repo1"}]
        if installation_gone:
            self.github_integration.config = {
                **self.github_integration.config,
                "installation_unavailable_since": 1704110400,
            }
        self.github_integration.save()
        mock_sync_repository_cache.side_effect = GitHubIntegrationError("token refresh after 401 failed")

        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:write"],
        )

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_repos/refresh/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == expected_status
        if installation_gone:
            data = response.json()
            assert data["installation_status"] == "unavailable"
            assert data["repositories"] == [{"id": 1, "name": "repo1", "full_name": "org/repo1"}]

    def test_refresh_github_repos_is_mapped_as_write_action(self):
        assert "refresh_github_repos" in IntegrationViewSet.scope_object_write_actions

    def test_refresh_github_repos_uses_dedicated_refresh_throttle(self):
        view = IntegrationViewSet()
        view.action = "refresh_github_repos"

        throttles = view.get_throttles()

        assert any(isinstance(throttle, GitHubRepositoryRefreshThrottle) for throttle in throttles)

    def test_github_repos_without_scope_fails(self, client: HttpClient):
        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["feature_flag:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/github_repos/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "integration:read" in response.json()["detail"]

    @pytest.mark.parametrize(
        "kind,scope,expected_status,expected_detail_substring",
        [
            ("slack", "integration:read", status.HTTP_200_OK, None),
            ("slack", "feature_flag:read", status.HTTP_403_FORBIDDEN, "integration:read"),
            # GitHub and Twilio resolve via the queryset, but the channels action's kind
            # guard rejects them with a 400 before SlackIntegration is constructed.
            ("github", "integration:read", status.HTTP_400_BAD_REQUEST, "Slack"),
            ("twilio", "integration:read", status.HTTP_400_BAD_REQUEST, "Slack"),
        ],
    )
    @patch("posthog.api.integration.SlackIntegration")
    def test_channels_action_auth_and_kind_matrix(
        self,
        mock_slack_class,
        kind: str,
        scope: str,
        expected_status: int,
        expected_detail_substring: str | None,
        client: HttpClient,
    ):
        if kind in SLACK_INTEGRATION_KINDS:
            target_integration = Integration.objects.create(
                team=self.team,
                kind=kind,
                integration_id=f"T_{kind.upper()}",
                config={"authed_user": {"id": "test_user_id"}},
                sensitive_config={"access_token": "test-token-123"},
                created_by=self.user,
            )
        elif kind == "github":
            target_integration = self.github_integration
        elif kind == "twilio":
            target_integration = self.twilio_integration
        else:
            raise ValueError(f"Unhandled kind in test parameters: {kind}")

        mock_slack_instance = MagicMock()
        mock_slack_instance.list_channels.return_value = [
            {
                "id": "C1",
                "name": "general",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            },
            {
                "id": "C2",
                "name": "random",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            },
        ]
        mock_slack_class.return_value = mock_slack_instance

        key_value = f"test_key_{kind}_{scope}".replace(":", "_").replace("-", "_")
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=[scope],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{target_integration.id}/channels/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == expected_status
        if expected_status == status.HTTP_200_OK:
            data = response.json()
            assert len(data["channels"]) == 2
            assert data["channels"][0]["id"] == "C1"
            assert data["channels"][0]["name"] == "general"
            assert data["channels"][0]["is_private_without_access"] is False
        elif expected_detail_substring is not None:
            assert expected_detail_substring in response.json()["detail"]

    @patch("posthog.api.integration.SlackIntegration")
    def test_channels_action_search_and_pagination(self, mock_slack_class, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_SEARCH",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        mock_slack_instance.list_channels.return_value = [
            {
                "id": "C1",
                "name": "general",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            },
            {
                "id": "C2",
                "name": "random",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            },
            {
                "id": "C3",
                "name": "engineering",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            },
            {
                "id": "CPRIVATE",
                "name": PRIVATE_CHANNEL_WITHOUT_ACCESS,
                "is_private": True,
                "is_member": False,
                "is_ext_shared": False,
                "is_private_without_access": True,
            },
        ]
        mock_slack_class.return_value = mock_slack_instance

        key_value = "test_key_slack_search"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        base_url = f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/channels/"

        response = client.get(
            f"{base_url}?search=eng&limit=10",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["channels"] == [
            {
                "id": "C3",
                "name": "engineering",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            }
        ]
        assert data["has_more"] is False

        response = client.get(
            f"{base_url}?limit=1&offset=1",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert len(data["channels"]) == 1
        assert data["channels"][0]["id"] == "C2"
        assert data["has_more"] is True

        last_page = client.get(data["next"], HTTP_AUTHORIZATION=f"Bearer {key_value}").json()
        assert [channel["id"] for channel in last_page["channels"]] == ["C3"]
        assert last_page["next"] is None

        mock_slack_instance.list_channels.assert_called_once()

    @pytest.mark.parametrize("owns_integration", [True, False])
    @pytest.mark.parametrize(
        "cache_state",
        [
            "present",
            "missing",
            "expires_during_lookup",
            "concurrent_lookup",
            "expires_during_merge",
            "redis_error_during_merge",
        ],
    )
    @override_settings(
        CACHE_SIGNING_KEYS=["n" * 32],
        CACHE_REQUIRE_SIGNED_OBJECTS=True,
        CACHES={
            **settings.CACHES,
            "default": {
                "BACKEND": "django_redis.cache.RedisCache",
                "LOCATION": "redis://slack-channel-cache-test:6379/0",
                "OPTIONS": {
                    "CLIENT_CLASS": "posthog.caching.refused_value_client.RefusedValueAsMissClient",
                    "SERIALIZER": "posthog.caching.signed_pickle_serializer.SignedPickleSerializer",
                    "COMPRESSOR": "posthog.caching.zstd_compressor.ZstdCompressor",
                    "CONNECTION_POOL_KWARGS": {"connection_class": FakeConnection},
                },
            },
        },
    )
    @patch("posthog.api.integration.SlackIntegration")
    def test_channels_action_id_lookup_updates_existing_search_cache(
        self, mock_slack_class: MagicMock, owns_integration: bool, cache_state: str, client: HttpClient
    ) -> None:
        counter_name = "posthog_redis_cache_value_signature_counter_total"
        counter_labels = {"outcome": "bad_signature"}
        before = REGISTRY.get_sample_value(counter_name, counter_labels) or 0.0
        integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_CACHE_TEST",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token"},
            created_by=self.user if owns_integration else None,
        )
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value("test_key_slack_cache"),
            scopes=["integration:read"],
        )
        base_url = f"/api/environments/{self.team.pk}/integrations/{integration.id}/channels/"
        cache_key = f"slack/{integration.id}/{owns_integration}/channels"
        other_cache_key = f"slack/{integration.id}/{not owns_integration}/channels"
        cached_data = {"channels": [], "lastRefreshedAt": timezone.now().isoformat()}
        cache.set(other_cache_key, cached_data, 30)
        if cache_state != "missing":
            cache.set(cache_key, cached_data, 30)
        channel: dict[str, str | bool] = {
            "id": "C_CACHE_TEST",
            "name": "release-updates",
            "is_private": owns_integration,
            "is_member": True,
            "is_ext_shared": False,
            "is_private_without_access": False,
        }

        def resolve_channel(*args: object) -> dict[str, str | bool]:
            if cache_state == "expires_during_lookup":
                cache.delete(cache_key)
            return channel

        mock_slack_class.return_value.get_channel_by_id.side_effect = resolve_channel
        redis_client = cast(Any, cache).client.get_client(write=True)
        original_eval = redis_client.eval
        competing_channel = {**channel, "id": "C_OTHER", "name": "other-channel"}
        changed = False

        def merge_with_concurrent_write(*args: object) -> object:
            nonlocal changed
            if not changed:
                changed = True
                if cache_state == "concurrent_lookup":
                    IntegrationViewSet._cache_slack_channel(cache_key, competing_channel)
                elif cache_state == "expires_during_merge":
                    cache.delete(cache_key)
                elif cache_state == "redis_error_during_merge":
                    raise RedisError("connection reset by peer")
            return original_eval(*args)

        with patch.object(redis_client, "eval", side_effect=merge_with_concurrent_write):
            response = client.get(
                base_url, {"channel_id": channel["id"]}, HTTP_AUTHORIZATION="Bearer test_key_slack_cache"
            )
        assert response.status_code == status.HTTP_200_OK
        resolved_channel = response.json()["channels"][0]
        assert resolved_channel["name"] == "release-updates"
        assert cache.get(other_cache_key) == cached_data
        mock_slack_class.return_value.get_channel_by_id.assert_called_once_with(
            channel["id"], owns_integration, "test_user_id"
        )

        if cache_state in ("present", "concurrent_lookup"):
            response = client.get(
                base_url, {"search": "release-updates"}, HTTP_AUTHORIZATION="Bearer test_key_slack_cache"
            )
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["channels"] == [resolved_channel]
            assert response.json()["lastRefreshedAt"] == cached_data["lastRefreshedAt"]
            assert 0 < cast(Any, cache).ttl(cache_key) <= 30
            if cache_state == "concurrent_lookup":
                assert {item["id"] for item in cache.get(cache_key)["channels"]} == {channel["id"], "C_OTHER"}
        elif cache_state == "redis_error_during_merge":
            assert cache.get(cache_key) == cached_data
        else:
            assert cache.get(cache_key) is None
        assert (REGISTRY.get_sample_value(counter_name, counter_labels) or 0.0) == before
        mock_slack_class.return_value.list_channels.assert_not_called()

    # The write-back runs only against Redis, so the default LocMem cache would make the
    # assertions below vacuous.
    @override_settings(
        CACHES={
            **settings.CACHES,
            "default": {
                "BACKEND": "django_redis.cache.RedisCache",
                "LOCATION": "redis://slack-channel-recheck-test:6379/0",
                "OPTIONS": {"CONNECTION_POOL_KWARGS": {"connection_class": FakeConnection}},
            },
        }
    )
    @patch("posthog.api.integration.SlackIntegration")
    def test_channels_action_force_refresh_rechecks_one_channel(self, mock_slack_class, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_RECHECK",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        # Slack now reports the app as a member, because someone invited it to the channel.
        mock_slack_instance.get_channel_by_id.return_value = {
            "id": "C1",
            "name": "general",
            "is_private": False,
            "is_member": True,
            "is_ext_shared": False,
            "is_private_without_access": False,
        }
        mock_slack_class.return_value = mock_slack_instance

        # The cached list still holds what Slack said before the invite.
        cache.set(
            f"slack/{slack_integration.id}/True/channels",
            {
                "channels": [
                    {
                        "id": "C1",
                        "name": "general",
                        "is_private": False,
                        "is_member": False,
                        "is_ext_shared": False,
                        "is_private_without_access": False,
                    }
                ],
                "lastRefreshedAt": (timezone.now() - timedelta(minutes=5)).isoformat(),
            },
            3600,
        )
        base_url = f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/channels/"
        client.force_login(self.user)

        cached_lookup = client.get(f"{base_url}?channel_id=C1")
        assert cached_lookup.status_code == status.HTTP_200_OK
        assert cached_lookup.json()["channels"][0]["is_member"] is False
        mock_slack_instance.get_channel_by_id.assert_not_called()

        forced_lookup = client.get(f"{base_url}?channel_id=C1&force_refresh=true")
        assert forced_lookup.status_code == status.HTTP_200_OK
        assert forced_lookup.json()["channels"][0]["is_member"] is True
        mock_slack_instance.get_channel_by_id.assert_called_once_with("C1", True, "test_user_id")

        # The live answer replaces its copy in the cached list, so the next plain load of the
        # picker does not report the app as missing all over again.
        listed = client.get(base_url)
        assert listed.status_code == status.HTTP_200_OK
        assert listed.json()["channels"][0]["is_member"] is True
        mock_slack_instance.list_channels.assert_not_called()

        # A channel Slack no longer returns leaves the cached list, so the picker stops offering it.
        mock_slack_instance.get_channel_by_id.return_value = None
        gone_lookup = client.get(f"{base_url}?channel_id=C1&force_refresh=true")
        assert gone_lookup.status_code == status.HTTP_200_OK
        assert gone_lookup.json()["channels"] == []

        listed_after_removal = client.get(base_url)
        assert listed_after_removal.status_code == status.HTTP_200_OK
        assert listed_after_removal.json()["channels"] == []
        mock_slack_instance.list_channels.assert_not_called()

    @patch("posthog.api.integration.SLACK_CHANNELS_INFO_LOOKUPS_PER_MINUTE", 2)
    @patch("posthog.api.integration.SlackIntegration")
    def test_channels_action_throttles_distinct_uncached_lookups(self, mock_slack_class, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_CHANNELS_BUDGET",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        mock_slack_instance.get_channel_by_id.return_value = None
        mock_slack_class.return_value = mock_slack_instance
        client.force_login(self.user)

        base_url = f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/channels/"
        # A forced lookup skips the cached list, and a miss caches nothing, so distinct ids would
        # otherwise reach Slack one conversations.info call at a time.
        for index, expected_status in enumerate(
            [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]
        ):
            response = client.get(f"{base_url}?channel_id=CPROBE{index}&force_refresh=true")
            assert response.status_code == expected_status
        assert mock_slack_instance.get_channel_by_id.call_count == 2

    @pytest.mark.parametrize(
        "query_string,expected_ids,expected_has_more",
        [
            # Default (no params) returns all visible (non-private-without-access) channels.
            ("", ["C1", "C2", "C3"], False),
            # Pagination beyond the dataset returns an empty page.
            ("?limit=10&offset=10", [], False),
            # Search + offset combine: "gen" fuzzy-matches general+engineering, offset=1 yields engineering.
            ("?search=gen&limit=1&offset=1", ["C3"], False),
        ],
        ids=["default-no-params", "offset-past-end", "search-with-offset"],
    )
    @patch("posthog.api.integration.SlackIntegration")
    def test_channels_action_pagination_scenarios(
        self,
        mock_slack_class,
        query_string: str,
        expected_ids: list[str],
        expected_has_more: bool,
        client: HttpClient,
    ):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_PAGE",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        mock_slack_instance.list_channels.return_value = [
            {
                "id": "C1",
                "name": "general",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            },
            {
                "id": "C2",
                "name": "random",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            },
            {
                "id": "C3",
                "name": "engineering",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            },
        ]
        mock_slack_class.return_value = mock_slack_instance

        key_value = (
            f"test_key_slack_page_{query_string or 'default'}".replace("?", "_").replace("&", "_").replace("=", "_")
        )
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/channels/{query_string}",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert [channel["id"] for channel in data["channels"]] == expected_ids
        assert data["has_more"] is expected_has_more

    @pytest.mark.parametrize(
        "search,expected_ids",
        [
            # "team-product" (C2) is a weaker fuzzy match on "product", so it ranks below the exact hit.
            ("product analytics", ["C1", "C2"]),
            ("product_analytics", ["C1", "C2"]),
            ("analytics product", ["C1", "C2"]),
            ("prod analy", ["C1"]),
            ("analytcs", ["C1"]),
            ("product-analytics", ["C1", "C2"]),
            ("team", ["C2", "C3"]),
            ("C2", ["C2"]),
            ("nonexistent channel", []),
        ],
        ids=[
            "spaces-match-hyphens",
            "underscores-match-hyphens",
            "reordered-tokens",
            "partial-tokens",
            "typo-tolerant",
            "exact-hyphenated",
            "shared-token-multi-match",
            "channel-id-paste",
            "no-match",
        ],
    )
    @patch("posthog.api.integration.SlackIntegration")
    def test_channels_action_fuzzy_search(
        self,
        mock_slack_class,
        search: str,
        expected_ids: list[str],
        client: HttpClient,
    ):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_SEARCH",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        mock_slack_instance.list_channels.return_value = [
            {
                "id": "C1",
                "name": "product-analytics",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            },
            {
                "id": "C2",
                "name": "team-product",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            },
            {
                "id": "C3",
                "name": "team-design",
                "is_private": False,
                "is_member": True,
                "is_ext_shared": False,
                "is_private_without_access": False,
            },
        ]
        mock_slack_class.return_value = mock_slack_instance

        key_value = f"test_key_slack_search_{search}".replace(" ", "_").replace("-", "_")
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/channels/?search={quote(search)}",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert [channel["id"] for channel in data["channels"]] == expected_ids

    @patch("posthog.api.integration.SlackIntegration")
    def test_users_action_lists_sorted_searched_and_paginated(self, mock_slack_class, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_USERS",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        mock_slack_instance.list_users.return_value = [
            {"id": "U2", "name": "robbie", "real_name": "Robbie C", "profile": {"display_name": "robbie"}},
            # Empty display name falls back to real_name, which also sorts this member first.
            {"id": "U1", "name": "andy.m", "real_name": "Andy Maguire", "profile": {"display_name": ""}},
        ]
        mock_slack_class.return_value = mock_slack_instance

        key_value = "test_key_slack_users"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )
        base_url = f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/users/"

        response = client.get(base_url, HTTP_AUTHORIZATION=f"Bearer {key_value}")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert data["users"] == [
            {"id": "U1", "name": "andy.m", "display_name": "Andy Maguire"},
            {"id": "U2", "name": "robbie", "display_name": "robbie"},
        ]
        assert data["has_more"] is False

        response = client.get(f"{base_url}?search=rob", HTTP_AUTHORIZATION=f"Bearer {key_value}")
        assert response.status_code == status.HTTP_200_OK
        assert [member["id"] for member in response.json()["users"]] == ["U2"]

        response = client.get(f"{base_url}?limit=1", HTTP_AUTHORIZATION=f"Bearer {key_value}")
        assert response.status_code == status.HTTP_200_OK
        data = response.json()
        assert [member["id"] for member in data["users"]] == ["U1"]
        assert data["has_more"] is True

        last_page = client.get(data["next"], HTTP_AUTHORIZATION=f"Bearer {key_value}").json()
        assert [member["id"] for member in last_page["users"]] == ["U2"]
        assert last_page["next"] is None
        assert last_page["previous"] is not None

    @patch("posthog.api.integration.SlackIntegration")
    def test_users_action_direct_lookup_and_kind_guard(self, mock_slack_class, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_USERS_LOOKUP",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        mock_slack_instance.get_user_by_id.return_value = {
            "id": "U42",
            "name": "andy.m",
            "real_name": "Andy Maguire",
            "profile": {"display_name": "andy"},
        }
        mock_slack_class.return_value = mock_slack_instance

        key_value = "test_key_slack_users_lookup"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/users/?user_id=U42",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )
        assert response.status_code == status.HTTP_200_OK
        assert response.json()["users"] == [{"id": "U42", "name": "andy.m", "display_name": "andy"}]
        assert response.json()["next"] is None and response.json()["previous"] is None
        mock_slack_instance.get_user_by_id.assert_called_once_with("U42")

        # Lookups are cached per id — hits and misses alike — so repeated probes can't spend the
        # workspace's Slack API quota one users.info call at a time.
        mock_slack_instance.get_user_by_id.reset_mock()
        mock_slack_instance.get_user_by_id.return_value = None
        for _ in range(2):
            response = client.get(
                f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/users/?user_id=UMISSING",
                HTTP_AUTHORIZATION=f"Bearer {key_value}",
            )
            assert response.status_code == status.HTTP_200_OK
            assert response.json()["users"] == []
        mock_slack_instance.get_user_by_id.assert_called_once_with("UMISSING")

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/users/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Slack" in response.json()["detail"]

    @patch("posthog.api.integration.SLACK_USERS_INFO_LOOKUPS_PER_MINUTE", 2)
    @patch("posthog.api.integration.SlackIntegration")
    def test_users_action_throttles_distinct_uncached_lookups(self, mock_slack_class, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_USERS_BUDGET",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        mock_slack_instance.get_user_by_id.return_value = None
        mock_slack_class.return_value = mock_slack_instance

        key_value = "test_key_slack_users_budget"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        # Distinct ids each miss the per-id cache; the per-integration budget is what stops them.
        for index, expected_status in enumerate(
            [status.HTTP_200_OK, status.HTTP_200_OK, status.HTTP_429_TOO_MANY_REQUESTS]
        ):
            response = client.get(
                f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/users/?user_id=UPROBE{index}",
                HTTP_AUTHORIZATION=f"Bearer {key_value}",
            )
            assert response.status_code == expected_status
        assert mock_slack_instance.get_user_by_id.call_count == 2

    @patch("posthog.api.integration.SlackIntegration")
    def test_users_action_maps_missing_scope_to_reconnect(self, mock_slack_class, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_USERS_SCOPE",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        # An install predating the `users:read` scope never granted it.
        mock_slack_instance.list_users.side_effect = SlackApiError(
            "Slack request failed", {"ok": False, "error": "missing_scope"}
        )
        mock_slack_class.return_value = mock_slack_instance

        key_value = "test_key_slack_users_scope"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/users/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        body = response.json()
        assert body["code"] == "slack_integration_inactive"
        assert "reconnect slack" in body["detail"].lower()

    @patch("posthog.api.integration.SlackIntegration")
    def test_users_action_serves_cached_list_while_a_refresh_is_in_flight(self, mock_slack_class, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_USERS_INFLIGHT",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        mock_slack_class.return_value = mock_slack_instance

        key = f"slack/{slack_integration.id}/users"
        cache.set(
            key,
            {
                "users": [{"id": "U1", "name": "andy.m", "display_name": "Andy Maguire"}],
                # Older than the refresh floor, so only the in-flight sentinel can hold this back.
                "lastRefreshedAt": (timezone.now() - timedelta(minutes=5)).isoformat(),
            },
            3600,
        )
        cache.add(f"{key}/filling", 1, 60)

        client.force_login(self.user)
        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/users/?force_refresh=true"
        )

        assert response.status_code == status.HTTP_200_OK
        assert [user["id"] for user in response.json()["users"]] == ["U1"]
        mock_slack_instance.list_users.assert_not_called()

    @patch("posthog.api.integration.SLACK_USERS_FILL_WAIT_SECONDS", 0.05)
    @patch("posthog.api.integration.SlackIntegration")
    def test_users_action_fills_when_a_cold_cache_fill_never_lands(self, mock_slack_class, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_USERS_COLD",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        mock_slack_instance.list_users.return_value = [
            {"id": "U1", "name": "andy.m", "real_name": "Andy Maguire", "profile": {"display_name": "Andy Maguire"}},
        ]
        mock_slack_class.return_value = mock_slack_instance

        key_value = "test_key_slack_users_cold"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        # Someone else holds the fill sentinel but never publishes a list — the loser has to fall
        # through and enumerate rather than answer from the empty cache it waited on.
        cache.delete(f"slack/{slack_integration.id}/users")
        cache.add(f"slack/{slack_integration.id}/users/filling", 1, 60)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/users/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_200_OK
        assert [user["id"] for user in response.json()["users"]] == ["U1"]
        mock_slack_instance.list_users.assert_called_once()

    def test_channels_action_with_missing_authed_user_returns_400(self, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_NOAUTHEDUSER",
            config={},
            sensitive_config={"access_token": "test-token"},
            created_by=self.user,
        )

        key_value = "test_key_no_authed_user"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/channels/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "authed_user" in response.json()["detail"]

    @pytest.mark.parametrize(
        "slack_error_code,expect_inactive",
        [
            ("account_inactive", True),
            ("invalid_auth", True),
            ("token_revoked", True),
            ("token_expired", True),
            # Slack's answer when the stored bot token is missing or not sent at all — a broken
            # install the user reconnects to fix, not a transient failure.
            ("not_authed", True),
            # A transient/unexpected Slack error must not be masked as an inactive-connection prompt.
            ("ratelimited", False),
        ],
    )
    @patch("posthog.api.integration.SlackIntegration")
    def test_channels_action_inactive_slack_returns_actionable_error(
        self,
        mock_slack_class,
        slack_error_code: str,
        expect_inactive: bool,
        client: HttpClient,
    ):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id=f"T_INACTIVE_{slack_error_code.upper()}",
            config={"authed_user": {"id": "test_user_id"}},
            sensitive_config={"access_token": "test-token-123"},
            created_by=self.user,
        )
        mock_slack_instance = MagicMock()
        mock_slack_instance.list_channels.side_effect = SlackApiError(
            "Slack request failed", {"ok": False, "error": slack_error_code}
        )
        mock_slack_class.return_value = mock_slack_instance

        key_value = f"test_key_inactive_{slack_error_code}"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        # Don't re-raise the transient case's unhandled error; assert on the 500 response instead.
        client.raise_request_exception = False
        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/channels/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        if expect_inactive:
            assert response.status_code == status.HTTP_400_BAD_REQUEST
            body = response.json()
            assert body["code"] == "slack_integration_inactive"
            assert "reconnect slack" in body["detail"].lower()
        else:
            assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR

    def test_create_integration_with_api_key_fails(self, client: HttpClient):
        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "github", "config": {"installation_id": "99999"}},
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "integration:write" in response.json()["detail"]

    def test_delete_integration_with_api_key_fails(self, client: HttpClient):
        key_value = "test_key_123"
        PersonalAPIKey.objects.create(
            label="Test Key",
            user=self.user,
            secure_value=hash_key_value(key_value),
            scopes=["integration:read"],
        )

        response = client.delete(
            f"/api/environments/{self.team.pk}/integrations/{self.github_integration.id}/",
            HTTP_AUTHORIZATION=f"Bearer {key_value}",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN
        assert "integration:write" in response.json()["detail"]

    def test_session_auth_shows_all_integrations(self, client: HttpClient):
        client.force_login(self.user)

        response = client.get(f"/api/environments/{self.team.pk}/integrations/")

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 2
        kinds = [integration["kind"] for integration in results]
        assert "github" in kinds
        assert "twilio" in kinds

    def test_list_and_retrieve_show_every_auth_type(self, client: HttpClient):
        client.force_login(self.user)
        token_row = Integration.objects._with_auth(Integration.AuthType.TOKEN).create(
            team=self.team, kind="github", integration_id="typed-in", sensitive_config={"token": "secret"}
        )
        source_row = Integration.objects._with_auth(Integration.AuthType.CREDENTIALS).create(
            team=self.team, kind="postgresql", integration_id="source", config={"warehouse_source_type": "Postgres"}
        )
        base_url = f"/api/environments/{self.team.pk}/integrations"

        with patch.object(GitHubIntegration, "ensure_account_name") as heal:
            listed = client.get(f"{base_url}/").json()["results"]
            retrieved = client.get(f"{base_url}/{token_row.id}/")
        repos = client.get(f"{base_url}/{token_row.id}/github_repos/")

        assert {(row["id"], row["auth_type"]) for row in listed} == {
            (self.github_integration.id, "oauth"),
            (self.twilio_integration.id, "token"),
            (token_row.id, "token"),
            (source_row.id, "credentials"),
        }
        # Code that does not state its auth types does not see the warehouse source row.
        assert not Integration.objects.filter(team=self.team, kind="postgresql").exists()
        assert retrieved.status_code == status.HTTP_200_OK
        assert (retrieved.json()["auth_type"], retrieved.json()["installation_status"]) == ("token", None)
        assert repos.status_code == status.HTTP_404_NOT_FOUND
        # Only the App row of the list heals its account name. The token row has no installation.
        assert heal.call_count == 1
        # Actions other than list, retrieve and destroy do not reach the warehouse source row.
        # `test_destroy_of_a_source_credentials_row` covers destroy.
        source_repos = client.get(f"{base_url}/{source_row.id}/github_repos/")
        assert source_repos.status_code == status.HTTP_404_NOT_FOUND

    def test_list_integrations_filtered_by_kind(self, client: HttpClient):
        client.force_login(self.user)

        response = client.get(f"/api/environments/{self.team.pk}/integrations/?kind=twilio")

        assert response.status_code == status.HTTP_200_OK
        results = response.json()["results"]
        assert len(results) == 1
        assert results[0]["kind"] == "twilio"

    def test_paginated_list_covers_every_integration_once(self, client: HttpClient):
        client.force_login(self.user)
        now = timezone.now()
        # Write the rows in the reverse of the order the endpoint must return, so a page that trusts
        # the physical row order fails this.
        Integration.objects.filter(pk=self.github_integration.pk).update(created_at=now)
        Integration.objects.filter(pk=self.twilio_integration.pk).update(created_at=now - timedelta(minutes=1))

        paged_ids = []
        for offset in [0, 1]:
            response = client.get(f"/api/environments/{self.team.pk}/integrations/?limit=1&offset={offset}")
            assert response.status_code == status.HTTP_200_OK
            paged_ids += [result["id"] for result in response.json()["results"]]

        assert paged_ids == [self.twilio_integration.id, self.github_integration.id]

    @pytest.mark.parametrize("deny_resource", [True, False], ids=["resource_level_none", "object_level_none"])
    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True
    )
    def test_list_and_retrieve_leave_out_integrations_the_member_may_not_view(
        self, client: HttpClient, deny_resource: bool
    ):
        member = User.objects.create_and_join(
            self.organization, "integration-viewer@example.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        granted, denied = self.github_integration, self.twilio_integration
        own = Integration.objects.create(team=self.team, kind="slack", integration_id="own", created_by=member)
        if deny_resource:
            AccessControl.objects.create(team=self.team, resource="integration", access_level="none")
            AccessControl.objects.create(
                team=self.team,
                resource="integration",
                resource_id=str(granted.id),
                access_level="viewer",
                organization_member=OrganizationMembership.objects.get(user=member, organization=self.organization),
            )
        else:
            AccessControl.objects.create(
                team=self.team, resource="integration", resource_id=str(denied.id), access_level="none"
            )
        client.force_login(member)
        base_url = f"/api/projects/{self.team.pk}/integrations"

        with (
            patch.object(GitHubIntegration, "ensure_account_name"),
            patch.object(GitHubIntegration, "installation_unavailable", return_value=False),
        ):
            listed = client.get(f"{base_url}/").json()
            granted_response = client.get(f"{base_url}/{granted.id}/")
        denied_response = client.get(f"{base_url}/{denied.id}/")

        assert {row["id"] for row in listed["results"]} == {granted.id, own.id}
        assert listed["count"] == 2
        assert granted_response.status_code == status.HTTP_200_OK
        assert denied_response.status_code == status.HTTP_403_FORBIDDEN

    @pytest.mark.parametrize("denied", [True, False], ids=["denied", "allowed"])
    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True
    )
    def test_retrieve_checks_object_access_rules_on_a_frozen_record(self, client: HttpClient, denied: bool):
        member = User.objects.create_and_join(
            self.organization, "integration-viewer@example.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        client.force_login(member)
        with fake_integrations_backend() as backend:
            row = backend.seed(
                team_id=self.team.id,
                kind="twilio",
                external_id="AC1",
                config={"account_sid": "AC1"},
                created_by_id=self.user.id,
            )
            if denied:
                AccessControl.objects.create(
                    team=self.team, resource="integration", resource_id=str(row.id), access_level="none"
                )

            response = client.get(f"/api/projects/{self.team.pk}/integrations/{row.id}/")

        assert response.status_code == (status.HTTP_403_FORBIDDEN if denied else status.HTTP_200_OK)
        if not denied:
            assert (response.json()["id"], response.json()["created_by"]["id"]) == (row.id, self.user.id)


class TestGithubAccountTypeHelper:
    @parameterized.expand(
        [
            ("organization", "Organization", "organization"),
            ("user", "User", "personal"),
            ("missing", None, None),
            ("unknown", "Bot", None),
        ]
    )
    def test_github_account_type(self, _name, owner_type, expected):
        assert github_account_type(owner_type) == expected


class TestGitHubIntegrationCreatedReporting:
    @pytest.fixture(autouse=True)
    def setup_environment(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "reporting@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    @patch("posthog.event_usage.report_user_action")
    @patch("posthog.models.integration.github.GitHubIntegration.fetch_installation_access")
    def test_reports_integration_created_once_per_installation(self, mock_fetch, mock_report):
        mock_fetch.return_value = GitHubInstallationAccess(
            installation_id="12345",
            installation_info={"account": {"type": "Organization", "login": "acme"}},
            access_token="ghs_token",
            token_expires_at=(timezone.now() + timedelta(hours=1)).isoformat(),
            repository_selection="selected",
        )

        GitHubIntegration.integration_from_installation_id("12345", self.team.id, self.user)

        assert mock_report.call_count == 1
        args, kwargs = mock_report.call_args
        assert args[1] == "integration created"
        assert args[2] == {
            "integration_kind": "github",
            "is_overwrite": False,
            "repo_owner_type": "Organization",
            "account_type": "organization",
        }
        assert kwargs["team"] == self.team

        # Reconnects and repeat installs re-run this, and must not read as new connections.
        GitHubIntegration.integration_from_installation_id("12345", self.team.id, self.user)

        assert mock_report.call_count == 1


class TestTwitterAdsIntegration:
    @pytest.fixture(autouse=True)
    def setup_environment(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    @pytest.mark.parametrize("key,secret", [("", "secret"), ("key", ""), ("", "")])
    def test_twitter_authorize_requires_app_settings(self, client: HttpClient, key: str, secret: str) -> None:
        client.force_login(self.user)
        with (
            override_settings(TWITTER_ADS_CONSUMER_KEY=key, TWITTER_ADS_CONSUMER_SECRET=secret),
            patch("posthog.models.integration.twitter_ads.requests.post") as http,
        ):
            response = client.get(f"/api/environments/{self.team.pk}/integrations/authorize/", {"kind": "twitter-ads"})
        assert response.status_code == 400
        assert response.json()["detail"] == "Kind not configured"
        http.assert_not_called()

    @override_settings(TWITTER_ADS_CONSUMER_KEY="fake-key", TWITTER_ADS_CONSUMER_SECRET="fake-secret")
    @patch("posthog.models.integration.twitter_ads.requests.post")
    def test_twitter_authorize_binds_and_callback_consumes_grant(self, http: MagicMock, client: HttpClient) -> None:
        client.force_login(self.user)
        request_token = MagicMock(
            status_code=200,
            text="oauth_token=fake-temporary&oauth_token_secret=fake-temporary-secret&oauth_callback_confirmed=true",
        )
        access_token = MagicMock(
            status_code=200,
            text="oauth_token=fake-access&oauth_token_secret=fake-access-secret&user_id=123&screen_name=example_ads",
        )
        http.side_effect = [request_token, access_token]
        next_url = "/data-warehouse/new?source=TwitterAds"
        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/authorize/", {"kind": "twitter-ads", "next": next_url}
        )
        assert response.status_code == 302
        assert response.headers["Location"] == "https://api.x.com/oauth/authorize?oauth_token=fake-temporary"
        assert cache.get(TwitterAdsIntegration.binding_key("fake-temporary")) == {
            "oauth_token_secret": "fake-temporary-secret",
            "team_id": self.team.pk,
            "user_id": self.user.pk,
            "next": next_url,
        }
        auth = http.call_args.kwargs["auth"]
        assert isinstance(auth, OAuth1)
        assert auth.client.callback_uri.endswith("/integrations/twitter-ads/callback")
        payload = {
            "kind": "twitter-ads",
            "config": {"oauth_token": "fake-temporary", "oauth_verifier": "fake-verifier"},
        }
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/", payload, content_type="application/json"
        )
        assert response.status_code == 201
        integration = Integration.objects.get(pk=response.json()["id"])
        assert integration.integration_id == "123"
        assert integration.config == {"screen_name": "example_ads", "user_id": "123", "next": next_url}
        assert integration.sensitive_config == {
            "oauth_token": "fake-access",
            "oauth_token_secret": "fake-access-secret",
        }
        assert "fake-access" not in response.content.decode()
        assert "fake-temporary" not in response.content.decode()
        assert cache.get(TwitterAdsIntegration.binding_key("fake-temporary")) is None
        auth = http.call_args.kwargs["auth"]
        assert auth.client.resource_owner_key == "fake-temporary"
        assert auth.client.resource_owner_secret == "fake-temporary-secret"
        assert auth.client.verifier == "fake-verifier"
        repeated = client.post(
            f"/api/environments/{self.team.pk}/integrations/", payload, content_type="application/json"
        )
        assert repeated.status_code == 400
        assert http.call_count == 2

    @pytest.mark.parametrize(
        "binding_case", ["different-user", "different-team", "unknown", "expired", "concurrent-use"]
    )
    @override_settings(TWITTER_ADS_CONSUMER_KEY="fake-key", TWITTER_ADS_CONSUMER_SECRET="fake-secret")
    def test_twitter_callback_rejects_unbound_tokens(self, client: HttpClient, binding_case: str) -> None:
        client.force_login(self.user)
        key = TwitterAdsIntegration.binding_key("fake-unbound")
        cache.delete(key)
        binding = {"oauth_token_secret": "fake-secret", "team_id": self.team.pk, "user_id": self.user.pk, "next": ""}
        if binding_case == "different-user":
            other = User.objects.create_and_join(self.organization, "other@example.com", "test")
            binding["user_id"] = other.pk
        elif binding_case == "different-team":
            other_team = Team.objects.create(organization=self.organization, name="Other project")
            binding["team_id"] = other_team.pk
        if binding_case != "unknown":
            cache.set(key, binding, timeout=0 if binding_case == "expired" else 600)
        with (
            patch("posthog.models.integration.twitter_ads.requests.post") as http,
            patch("posthog.models.integration.twitter_ads.cache.delete", return_value=False)
            if binding_case == "concurrent-use"
            else nullcontext(),
        ):
            response = client.post(
                f"/api/environments/{self.team.pk}/integrations/",
                {"kind": "twitter-ads", "config": {"oauth_token": "fake-unbound", "oauth_verifier": "fake-verifier"}},
                content_type="application/json",
            )
        assert response.status_code == 400
        assert not Integration.objects.filter(team=self.team, kind="twitter-ads").exists()
        http.assert_not_called()
        cache.delete(key)

    @pytest.mark.parametrize("next_url", ["https://example.com/", "//example.com/", "/\\example.com/"])
    @override_settings(TWITTER_ADS_CONSUMER_KEY="fake-key", TWITTER_ADS_CONSUMER_SECRET="fake-secret")
    def test_twitter_authorize_rejects_external_next_url(self, client: HttpClient, next_url: str) -> None:
        client.force_login(self.user)
        with patch("posthog.models.integration.twitter_ads.requests.post") as http:
            response = client.get(
                f"/api/environments/{self.team.pk}/integrations/authorize/", {"kind": "twitter-ads", "next": next_url}
            )
        assert response.status_code == 400
        http.assert_not_called()

    @pytest.mark.parametrize("provider_response", ["denied", "missing-secret", "unconfirmed", "network"])
    @override_settings(TWITTER_ADS_CONSUMER_KEY="fake-key", TWITTER_ADS_CONSUMER_SECRET="fake-secret")
    def test_twitter_provider_failure_exposes_no_credentials(self, client: HttpClient, provider_response: str) -> None:
        client.force_login(self.user)
        payload = "oauth_token=fake-temporary&oauth_token_secret=fake-secret&oauth_callback_confirmed=true"
        if provider_response == "missing-secret":
            payload = "oauth_token=fake-temporary&oauth_callback_confirmed=true"
        elif provider_response == "unconfirmed":
            payload = payload.replace("confirmed=true", "confirmed=false")
        provider = requests.Response()
        provider.status_code = 401 if provider_response == "denied" else 200
        provider._content = payload.encode()
        with patch(
            "posthog.models.integration.twitter_ads.requests.post",
            return_value=provider,
            side_effect=requests.ConnectionError("fake-secret") if provider_response == "network" else None,
        ):
            response = client.get(f"/api/environments/{self.team.pk}/integrations/authorize/", {"kind": "twitter-ads"})
        assert response.status_code == 400
        assert "fake-secret" not in response.content.decode()
        assert "fake-temporary" not in response.content.decode()


class TestGitHubIntegrationStateValidation:
    @pytest.fixture(autouse=True)
    def setup_environment(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    def _github_config(self, **overrides):
        base = {"installation_id": "12345", "state": "valid-token", "code": "oauth-code-abc"}
        base.update(overrides)
        return base

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_create_github_integration_without_state_rejected(self, mock_from_install, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "github", "config": {"installation_id": "12345", "code": "some-code"}},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "state token must be provided" in response.json()["detail"]
        mock_from_install.assert_not_called()

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_create_github_integration_without_code_rejected(self, mock_from_install, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "github", "config": {"installation_id": "12345", "state": "some-state"}},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "OAuth code must be provided" in response.json()["detail"]
        mock_from_install.assert_not_called()

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_create_github_integration_with_invalid_state_rejected(self, mock_from_install, client: HttpClient):
        client.force_login(self.user)
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token="correct-token",
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url="" or None,
            ),
        )

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "github", "config": self._github_config(state="wrong-token")},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid or expired state token" in response.json()["detail"]
        mock_from_install.assert_not_called()

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_create_github_integration_with_expired_state_rejected(self, mock_from_install, client: HttpClient):
        client.force_login(self.user)
        # No token in cache = expired

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "github", "config": self._github_config(state="some-token")},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid or expired state token" in response.json()["detail"]
        mock_from_install.assert_not_called()

    def test_github_prepare_callback_stores_authorize_state(self, client: HttpClient):
        client.force_login(self.user)
        next_path = (
            f"/account-connected/github-integration?provider=github&project_id={self.team.pk}&connect_from=posthog_code"
        )

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/github/prepare_callback/",
            {"next": next_path},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_204_NO_CONTENT
        pending_token = cache.get(f"github_authorize_pending:{self.user.id}")
        assert pending_token
        cached = cache.get(f"github_authorize:{pending_token}")
        assert cached is not None
        assert cached["next"] == next_path
        assert cached["token"] == pending_token
        assert cached["team_id"] == self.team.pk

    def test_github_authorize_rejects_absolute_next_url(self, client: HttpClient):
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/authorize/",
            {"kind": "github", "next": "https://evil.com"},
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "next must be a relative path" in response.json()["detail"]

    @override_settings(TIKTOK_ADS_CLIENT_ID="tiktok-app-id", TIKTOK_ADS_CLIENT_SECRET="tiktok-secret")
    @patch("posthog.api.integration.report_user_action")
    def test_oauth_authorize_captures_handoff(self, mock_report, client: HttpClient):
        # An authorize-page rejection (e.g. TikTok's "app has been blocked") never returns to us, so
        # this hand-off event is the only leg we can record for the OAuth-start funnel.
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/authorize/",
            {"kind": "tiktok-ads"},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert response["Location"].startswith("https://business-api.tiktok.com/portal/auth")
        mock_report.assert_called_once()
        assert mock_report.call_args.args[1] == "integration authorize started"
        assert mock_report.call_args.args[2] == {"integration_kind": "tiktok-ads"}

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.verify_user_installation_access")
    @patch("posthog.models.integration.github.GitHubIntegration.github_user_from_code")
    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    @patch("posthog.api.github_callback.team_services.user_github_integration_from_installation")
    def test_create_github_integration_with_valid_state_succeeds(
        self, mock_user_integration, mock_from_install, mock_from_code, mock_verify, client: HttpClient
    ):
        from posthog.models.integration import GitHubUserAuthorization

        client.force_login(self.user)
        state_token = "valid-token-abc123"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url="" or None,
            ),
        )

        mock_from_code.return_value = GitHubUserAuthorization(
            gh_id=42,
            gh_login="testuser",
            access_token="ghu_test",
            refresh_token=None,
            access_token_expires_in=None,
            refresh_token_expires_in=None,
        )
        mock_verify.return_value = True
        mock_integration = Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="12345",
            config={"installation_id": "12345"},
            sensitive_config={"access_token": "ghs_test"},
        )
        mock_from_install.return_value = mock_integration

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "github", "config": self._github_config(state=state_token)},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        mock_from_code.assert_called_once_with("oauth-code-abc")
        mock_verify.assert_called_once_with("12345", "ghu_test", require_installation_owner=False)
        mock_from_install.assert_called_once_with("12345", self.team.pk, self.user)
        # Token consumed — cannot be reused
        assert cache.get(f"github_authorize:{state_token}") is None
        assert cache.get(f"github_authorize_pending:{self.user.id}") is None

    # Deliberately does not mock `integration_from_installation_id`: this serializer branch reaches it,
    # and mocking it hides whichever of the two emitters is wrong.
    @patch("posthog.api.integration.report_user_action")
    @patch("posthog.event_usage.report_user_action")
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.verify_user_installation_access")
    @patch("posthog.models.integration.github.GitHubIntegration.github_user_from_code")
    @patch("posthog.models.integration.github.GitHubIntegration.fetch_installation_access")
    def test_create_github_integration_reports_created_exactly_once(
        self,
        mock_fetch,
        mock_from_code,
        mock_verify,
        mock_model_report,
        mock_serializer_report,
        client: HttpClient,
    ):
        from posthog.models.integration import GitHubUserAuthorization

        client.force_login(self.user)
        state_token = "account-type-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=None,
            ),
        )
        mock_from_code.return_value = GitHubUserAuthorization(
            gh_id=42,
            gh_login="testuser",
            access_token="ghu_test",
            refresh_token=None,
            access_token_expires_in=None,
            refresh_token_expires_in=None,
        )
        mock_verify.return_value = True
        mock_fetch.return_value = GitHubInstallationAccess(
            installation_id="12345",
            installation_info={"account": {"type": "Organization", "login": "acme"}},
            access_token="ghs_token",
            token_expires_at=(timezone.now() + timedelta(hours=1)).isoformat(),
            repository_selection="selected",
        )

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "github", "config": self._github_config(state=state_token)},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        # The serializer reports every other kind, but must stay silent for github.
        assert mock_serializer_report.call_count == 0
        # The same request also links the personal account, so filter to the team event.
        created_calls = [c for c in mock_model_report.call_args_list if c.args[1] == "integration created"]
        assert len(created_calls) == 1
        props = created_calls[0].args[2]
        assert props["integration_kind"] == "github"
        assert props["repo_owner_type"] == "Organization"
        assert props["account_type"] == "organization"

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.verify_user_installation_access")
    @patch("posthog.models.integration.github.GitHubIntegration.github_user_from_code")
    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    @patch("posthog.api.github_callback.team_services.user_github_integration_from_installation")
    def test_create_github_integration_state_token_single_use(
        self, mock_user_integration, mock_from_install, mock_from_code, mock_verify, client: HttpClient
    ):
        from posthog.models.integration import GitHubUserAuthorization

        client.force_login(self.user)
        state_token = "single-use-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url="" or None,
            ),
        )

        mock_from_code.return_value = GitHubUserAuthorization(
            gh_id=42,
            gh_login="testuser",
            access_token="ghu_test",
            refresh_token=None,
            access_token_expires_in=None,
            refresh_token_expires_in=None,
        )
        mock_verify.return_value = True
        mock_integration = Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="12345",
            config={"installation_id": "12345"},
            sensitive_config={"access_token": "ghs_test"},
        )
        mock_from_install.return_value = mock_integration

        # First request succeeds
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "github", "config": self._github_config(state=state_token)},
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_201_CREATED

        # Second request with same token fails
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "github", "config": self._github_config(state=state_token)},
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid or expired state token" in response.json()["detail"]

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_create_github_integration_cross_user_state_rejected(self, mock_from_install, client: HttpClient):
        other_user = User.objects.create_and_join(
            self.organization, "attacker@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )
        client.force_login(other_user)
        # Token belongs to self.user, not other_user
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token="victim-token",
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url="" or None,
            ),
        )

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "github", "config": self._github_config(state="victim-token")},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Invalid or expired state token" in response.json()["detail"]
        mock_from_install.assert_not_called()

    @patch("posthog.models.integration.github.GitHubIntegration.github_user_from_code")
    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_create_github_integration_code_exchange_failure_rejected(
        self, mock_from_install, mock_from_code, client: HttpClient
    ):
        client.force_login(self.user)
        state_token = "valid-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url="" or None,
            ),
        )

        mock_from_code.return_value = None

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "github", "config": self._github_config(state=state_token)},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Failed to exchange the OAuth code" in response.json()["detail"]
        mock_from_install.assert_not_called()

    @patch("posthog.models.integration.github.GitHubIntegration.github_user_from_code")
    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_create_github_integration_rejects_foreign_installation_id(
        self, mock_from_install, mock_user_from_code, client: HttpClient
    ):
        """A user must not be able to write a personal UserIntegration carrying another
        tenant's GitHub installation tokens by submitting a foreign ``installation_id``
        alongside their own valid state token and OAuth code.

        The state token cached at ``/integrations/authorize`` binds only to the calling
        user's id, and the GitHub App's JWT can mint installation tokens for any of the
        App's installations — so per-user authorization for the supplied
        ``installation_id`` must be enforced in the create path itself (e.g. by calling
        GitHub's ``/user/installations/{installation_id}/repositories`` with the OAuth
        user token before persisting, or by binding ``installation_id`` into the cached
        state). Without that check, the auto-created UserIntegration would let the caller
        act as themselves on repos belonging to a different tenant.
        """
        from posthog.models.integration import GitHubUserAuthorization
        from posthog.models.user_integration import UserIntegration

        FOREIGN_INSTALLATION_ID = "999888777"  # belongs to another tenant
        ATTACKER_GH_LOGIN = "mallory"
        ATTACKER_USER_TOKEN = "gho_attacker_user_token"  # nosec
        VICTIM_INSTALLATION_TOKEN = "ghs_victim_installation_token"  # nosec

        client.force_login(self.user)
        state_token = "valid-attacker-state"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url="" or None,
            ),
        )

        # The App-JWT call in integration_from_installation_id succeeds for any of the
        # App's installations (this is intrinsic to GitHub Apps — the JWT is App-scoped,
        # not user-scoped), so per-user authorization must be forced separately.
        foreign_integration = Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id=FOREIGN_INSTALLATION_ID,
            config={
                "installation_id": FOREIGN_INSTALLATION_ID,
                "expires_in": 3600,
                "refreshed_at": int(time.time()),
                "repository_selection": "all",
                "account": {"type": "Organization", "name": "victim-org"},
            },
            sensitive_config={"access_token": VICTIM_INSTALLATION_TOKEN},
            created_by=self.user,
        )
        mock_from_install.return_value = foreign_integration

        # Caller's OAuth code exchange returns their identity + user-to-server token.
        # This token does NOT have access to FOREIGN_INSTALLATION_ID; the create path
        # must confirm that with GitHub before persisting any user-scoped credentials.
        mock_user_from_code.return_value = GitHubUserAuthorization(
            gh_id=12345,
            gh_login=ATTACKER_GH_LOGIN,
            access_token=ATTACKER_USER_TOKEN,
            refresh_token="ghr_attacker_refresh",
            access_token_expires_in=28800,
            refresh_token_expires_in=15897600,
        )

        client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {
                "kind": "github",
                "config": {
                    "installation_id": FOREIGN_INSTALLATION_ID,
                    "state": state_token,
                    "code": "attacker_oauth_code",
                },
            },
            content_type="application/json",
        )

        # No UserIntegration may be written for an installation the caller has not been
        # confirmed to own. Either the request is rejected, or it succeeds without the
        # auto-create — both are acceptable; the row simply must not exist.
        attacker_user_integration = UserIntegration.objects.filter(
            user=self.user, kind="github", integration_id=FOREIGN_INSTALLATION_ID
        ).first()

        assert attacker_user_integration is None, (
            "A UserIntegration was written carrying a foreign installation's access token "
            "without confirming the caller owns the installation. The create path must call "
            "GitHub's /user/installations/{installation_id}/repositories with the OAuth user "
            "token (or otherwise bind installation_id into the cached state) before writing."
        )


class TestGitHubTeamIntegrationComplete:
    @pytest.fixture(autouse=True)
    def setup_environment(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    def _team_github_integration(self, installation_id: str = "12345") -> Integration:
        return Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id=installation_id,
            config={"installation_id": installation_id},
            sensitive_config={"access_token": "ghs_test"},
        )

    def _github_user_authorization(self) -> GitHubUserAuthorization:
        return GitHubUserAuthorization(
            gh_id=42,
            gh_login="testuser",
            access_token="ghu_test",
            refresh_token=None,
            access_token_expires_in=None,
            refresh_token_expires_in=None,
        )

    @pytest.mark.parametrize(
        "query,must_not_contain",
        [
            ({"installation_id": "12345", "code": "abc", "setup_action": "install"}, []),
            (
                {
                    "installation_id": "12345",
                    "code": "abc",
                    "state": urlencode({"token": "personal-token", "source": "user_integration"}),
                },
                ["/complete/github-link"],
            ),
        ],
    )
    def test_unauthenticated_redirects_to_login(self, query, must_not_contain, client: HttpClient):
        response = client.get("/integrations/github/callback/", query)
        assert response.status_code == status.HTTP_302_FOUND
        location = response["Location"]
        assert location.startswith("/login?next=")
        assert "/integrations/github/callback" in location
        for forbidden in must_not_contain:
            assert forbidden not in location

    def test_github_error_redirects_with_setup_error(self, client: HttpClient):
        client.force_login(self.user)
        next_path = f"/project/{self.team.pk}/integrations/github"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token="t",
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path,
            ),
        )

        response = client.get("/integrations/github/callback/", {"error": "access_denied"})

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_setup_error=access_denied" in response["Location"]
        assert next_path in response["Location"]

    @override_settings(GITHUB_APP_CLIENT_ID="client_id", SITE_URL="https://us.posthog.com")
    def test_team_install_via_oauth_callback_routes_to_team_not_personal(self, client: HttpClient):
        # "Connect organization" seeds TEAM_INSTALL and sends the user to the App install URL. When
        # the App is already installed, GitHub returns to the OAuth callback URL (/complete/github-link/)
        # rather than the setup URL. The dispatcher must still complete this as a team flow — not hand it
        # to the personal finisher, which would link the installation personally and never create the team
        # Integration (landing on user-personal-integrations).
        client.force_login(self.user)
        next_path = f"/project/{self.team.pk}/settings/environment-integrations"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token="team-install-token",
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path,
            ),
        )

        response = client.get(
            "/complete/github-link/",
            {
                "installation_id": "75826265",
                "setup_action": "update",
                "state": urlencode({"token": "team-install-token"}),
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        # Installation isn't a team integration yet, so the team flow bounces to team OAuth to mint a
        # code — it must NOT land on the personal success page.
        assert "github.com/login/oauth/authorize" in response["Location"]
        assert "user-personal-integrations" not in response["Location"]

    def test_missing_installation_id_redirects_pending(self, client: HttpClient):
        client.force_login(self.user)
        next_path = f"/project/{self.team.pk}/integrations/github"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token="t",
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path,
            ),
        )

        response = client.get("/integrations/github/callback/")

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_install_pending=1" in response["Location"]

    @patch("posthog.api.github_callback.install_requests.GitHubIntegration.github_user_from_code")
    def test_missing_installation_id_records_install_request(self, mock_from_code, client: HttpClient):
        # Team-flow counterpart of the personal flow's pending-approval recording
        # (test_user_integration.py): same durable GitHubInstallRequest row, reached from the
        # team-connect entry point instead of the personal one.
        client.force_login(self.user)
        mock_from_code.return_value = self._github_user_authorization()
        state_token = "pending-token-with-code"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=f"/project/{self.team.pk}/integrations/github",
            ),
        )

        response = client.get(
            "/integrations/github/callback/",
            {"setup_action": "request", "code": "gh-code", "state": urlencode({"token": state_token})},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_install_pending=1" in response["Location"]
        install_request = GitHubInstallRequest.objects.get(user=self.user)
        assert install_request.github_user_id == 42
        assert install_request.github_login == "testuser"
        assert install_request.status == GitHubInstallRequest.Status.PENDING

    def test_abandoned_install_records_no_install_request(self, client: HttpClient):
        # Backing out of the install screen (no setup_action=request) reaches the same
        # missing-installation_id branch, but must not leave a durable pending row: nothing
        # would ever clear it, so the client would poll a wait that never started.
        client.force_login(self.user)
        state_token = "abandoned-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=f"/project/{self.team.pk}/integrations/github",
            ),
        )

        response = client.get(
            "/integrations/github/callback/",
            {"setup_action": "", "state": urlencode({"token": state_token})},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert not GitHubInstallRequest.objects.filter(user=self.user).exists()

    @patch("posthog.api.github_callback.install_requests.GitHubIntegration.github_user_from_code")
    @patch("posthog.api.github_callback.team_services.report_user_action")
    def test_pending_without_callback_state_is_not_reported_or_recorded(self, mock_report, mock_from_code):
        # No stored authorize state: anyone logged in can be sent to this URL cross-site. It still
        # redirects, but recording it would let a hand-typed URL inflate the approval-request metric
        # and attribute it to whichever project the user happens to have open. A durable row is worse
        # still: with an attacker's OAuth code in the link it would be keyed to their GitHub account.
        mock_from_code.return_value = self._github_user_authorization()
        client = HttpClient()
        client.force_login(self.user)

        response = client.get("/integrations/github/callback/", {"setup_action": "request", "code": "gh-code"})

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_install_pending=1" in response["Location"]
        assert mock_report.call_count == 0
        assert not GitHubInstallRequest.objects.filter(user=self.user).exists()

    @parameterized.expand(
        [
            # GitHub sends setup_action=request when the user asked an org owner to approve the install.
            ("owner_approval_requested", "request", "request", True),
            ("left_without_installing", "", None, False),
        ]
    )
    @patch("posthog.api.github_callback.team_services.report_user_action")
    def test_missing_installation_id_reports_pending(
        self, _name, setup_action, expected_setup_action, expected_requested_approval, mock_report
    ):
        client = HttpClient()
        client.force_login(self.user)
        state_token = "pending-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=f"/project/{self.team.pk}/integrations/github",
            ),
        )

        response = client.get(
            "/integrations/github/callback/",
            {"setup_action": setup_action, "state": urlencode({"token": state_token})},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert mock_report.call_count == 1
        args, kwargs = mock_report.call_args
        assert args[1] == "integration install pending"
        assert args[2] == {
            "integration_kind": "github",
            "setup_action": expected_setup_action,
            "requested_approval": expected_requested_approval,
        }
        assert kwargs["team"] == self.team

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.verify_user_installation_access")
    @patch("posthog.models.integration.github.GitHubIntegration.github_user_from_code")
    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    @patch("posthog.api.github_callback.team_services.user_github_integration_from_installation")
    def test_success_redirects_to_next_with_integration_id(
        self, mock_user_integration, mock_from_install, mock_from_code, mock_verify, client: HttpClient
    ):
        client.force_login(self.user)
        next_path = (
            f"/account-connected/github-integration?provider=github&project_id={self.team.pk}&connect_from=posthog_code"
        )
        state_token = "valid-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path or None,
            ),
        )

        mock_from_code.return_value = self._github_user_authorization()
        mock_verify.return_value = True
        mock_from_install.return_value = self._team_github_integration()

        response = client.get(
            "/integrations/github/callback/",
            {
                "installation_id": "12345",
                "code": "oauth-code-abc",
                "setup_action": "install",
                "state": urlencode({"next": next_path, "token": state_token}),
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        location = response["Location"]
        assert "account-connected/github-integration" in location
        assert "integration_id=" in location
        assert "installation_id=12345" in location
        assert cache.get(f"github_authorize:{state_token}") is None
        assert cache.get(f"github_authorize_pending:{self.user.id}") is None

    def test_forged_state_cannot_complete_team_install(self, client: HttpClient):
        member = User.objects.create_and_join(
            self.organization, "member@posthog.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        client.force_login(member)

        # No valid authorize state — the member supplies the team via the user-controlled `state` `next`,
        # which resolves team_id purely from the path. Membership now suffices to *add* an integration, so
        # state-token validation (not the permission gate) is what must stop a forged callback from creating one.
        next_path = f"/project/{self.team.pk}/integrations/github"
        response = client.get(
            "/integrations/github/callback/",
            {
                "installation_id": "12345",
                "code": "oauth-code-abc",
                "setup_action": "install",
                "state": urlencode({"next": next_path, "token": "no-such-token"}),
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_setup_error=invalid_state" in response["Location"]
        assert not Integration.objects.filter(team=self.team, kind="github").exists()

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.verify_user_installation_access")
    @patch("posthog.models.integration.github.GitHubIntegration.github_user_from_code")
    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    @patch("posthog.api.github_callback.team_services.user_github_integration_from_installation")
    def test_member_can_complete_fresh_team_install(
        self, mock_user_integration, mock_from_install, mock_from_code, mock_verify, client: HttpClient
    ):
        # Adding a brand-new integration only requires project membership.
        member = User.objects.create_and_join(
            self.organization, "member@posthog.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        client.force_login(member)
        next_path = f"/project/{self.team.pk}/settings/environment-integrations"
        state_token = "member-install-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=member.id,
                team_id=self.team.pk,
                next_url=next_path,
            ),
        )
        mock_from_code.return_value = self._github_user_authorization()
        mock_verify.return_value = True
        # side_effect (not return_value) so the row is created when execute runs — after the
        # permission check — matching a genuine first-time install where nothing exists yet.
        mock_from_install.side_effect = lambda *args, **kwargs: self._team_github_integration()

        response = client.get(
            "/integrations/github/callback/",
            {
                "installation_id": "12345",
                "code": "oauth-code-abc",
                "setup_action": "install",
                "state": urlencode({"next": next_path, "token": state_token}),
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_setup_error" not in response["Location"]
        assert Integration.objects.filter(team=self.team, kind="github", integration_id="12345").exists()

    def test_member_cannot_modify_existing_team_integration(self, client: HttpClient):
        # An integration already exists, so completing the callback would *modify* it — that still needs admin.
        existing = self._team_github_integration()
        member = User.objects.create_and_join(
            self.organization, "member@posthog.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        client.force_login(member)
        next_path = f"/project/{self.team.pk}/integrations/github"

        response = client.get(
            "/integrations/github/callback/",
            {
                "installation_id": "12345",
                "setup_action": "update",
                "state": urlencode({"next": next_path, "token": "no-such-token"}),
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_setup_error=insufficient_permissions" in response["Location"]
        # The existing integration must be untouched — no member-driven reconnect.
        assert Integration.objects.filter(id=existing.id).count() == 1

    @patch(
        "products.access_control.backend.facade.user_access_control.UserAccessControl.access_controls_supported", True
    )
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.verify_user_installation_access")
    @patch("posthog.api.github_callback.team_services.usable_personal_github_token", return_value="gho_member")
    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_setup_callback_ignores_installation_linked_only_in_inaccessible_project(
        self, mock_from_install, _mock_personal_token, mock_verify, client: HttpClient
    ):
        self.organization.available_product_features = [{"key": AvailableFeature.ACCESS_CONTROL}]
        self.organization.save()
        private_team = Team.objects.create(organization=self.organization, name="Private project")
        AccessControl.objects.create(
            team=private_team, resource="project", resource_id=str(private_team.id), access_level="none"
        )
        Integration.objects.create(
            team=private_team,
            kind="github",
            integration_id="12345",
            config={"installation_id": "12345"},
            sensitive_config={"access_token": "ghs_private_project"},
        )
        member = User.objects.create_and_join(
            self.organization, "member@posthog.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        client.force_login(member)
        next_path = f"/project/{self.team.pk}/integrations/github"
        state_token = "member-setup-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=member.id,
                team_id=self.team.pk,
                next_url=next_path,
            ),
        )
        mock_verify.return_value = True
        mock_from_install.side_effect = lambda *args, **kwargs: self._team_github_integration()

        response = client.get(
            "/integrations/github/callback/",
            {"installation_id": "12345", "state": urlencode({"next": next_path, "token": state_token})},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert not Integration.objects.filter(team=self.team, kind="github", integration_id="12345").exists()
        mock_from_install.assert_not_called()

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.verify_user_installation_access")
    @patch("posthog.models.integration.github.GitHubIntegration.github_user_from_code")
    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    @patch("posthog.api.github_callback.team_services.user_github_integration_from_installation")
    def test_environment_integrations_flow_uses_team_id_from_authorize_cache(
        self, mock_user_integration, mock_from_install, mock_from_code, mock_verify, client: HttpClient
    ):
        client.force_login(self.user)

        next_path = f"/project/{self.team.pk}/settings/environment-integrations"
        state_token = "legacy-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path or None,
            ),
        )

        mock_from_code.return_value = self._github_user_authorization()
        mock_verify.return_value = True
        mock_from_install.return_value = self._team_github_integration()

        response = client.get(
            "/integrations/github/callback/",
            {
                "installation_id": "12345",
                "code": "oauth-code-abc",
                "setup_action": "install",
                "state": urlencode({"next": next_path, "token": state_token}),
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_setup_error=invalid_state" not in response["Location"]
        assert "integration_id=" in response["Location"]

    @patch("posthog.models.integration.github.GitHubIntegration.verify_user_installation_access", return_value=True)
    @patch("posthog.models.integration.github.GitHubIntegration.client_request")
    @patch("posthog.models.integration.github.GitHubIntegration.github_user_from_code")
    def test_personal_github_setup_finishes_inline(
        self, mock_user_from_code, mock_client_request, mock_verify, client: HttpClient
    ):
        client.force_login(self.user)
        state_token = "personal-install-token"
        state = urlencode({"token": state_token, "source": "user_integration"})
        store_unified_authorize_state(
            GitHubAuthorizeState(token=state_token, flow=FlowKind.PERSONAL_INSTALL, user_id=self.user.id),
        )

        mock_user_from_code.return_value = GitHubUserAuthorization(
            gh_id=99,
            gh_login="octocat",
            access_token="gho_access",
            refresh_token="ghr_refresh",
            access_token_expires_in=28800,
            refresh_token_expires_in=15897600,
        )
        mock_install_info = MagicMock(status_code=200)
        mock_install_info.json.return_value = {
            "account": {"type": "User", "login": "octocat"},
        }
        mock_access_token = MagicMock(status_code=201)
        mock_access_token.json.return_value = {
            "token": "ghs_install_token",
            "expires_at": "2099-01-01T00:00:00Z",
            "repository_selection": "selected",
        }
        mock_client_request.side_effect = [mock_install_info, mock_access_token]

        response = client.get(
            "/integrations/github/callback/",
            {
                "installation_id": "12345",
                "code": "oauth-code-abc",
                "setup_action": "install",
                "state": state,
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_link_success=1" in response["Location"]
        assert "/complete/github-link" not in response["Location"]
        mock_user_from_code.assert_called_once_with("oauth-code-abc")

    @patch("posthog.models.integration.github.GitHubIntegration.verify_user_installation_access", return_value=True)
    @patch("posthog.models.integration.github.GitHubIntegration.client_request")
    @patch("posthog.models.integration.github.GitHubIntegration.github_user_from_code")
    def test_personal_github_setup_with_forged_team_next_still_finishes_personal(
        self, mock_user_from_code, mock_client_request, mock_verify, client: HttpClient
    ):
        # A personal install whose callback `state` has been tampered — `source=user_integration`
        # stripped and a team `next` injected — must route by the server-side cached flow to the
        # personal finisher, never fall through to team setup. self.user is an org admin, so without
        # flow-based routing the forged `next` would otherwise reach team setup and pass its admin gate.
        client.force_login(self.user)
        state_token = "personal-install-token"
        forged_state = urlencode({"token": state_token, "next": f"/project/{self.team.pk}/integrations/github"})
        store_unified_authorize_state(
            GitHubAuthorizeState(token=state_token, flow=FlowKind.PERSONAL_INSTALL, user_id=self.user.id),
        )

        mock_user_from_code.return_value = GitHubUserAuthorization(
            gh_id=99,
            gh_login="octocat",
            access_token="gho_access",
            refresh_token="ghr_refresh",
            access_token_expires_in=28800,
            refresh_token_expires_in=15897600,
        )
        mock_install_info = MagicMock(status_code=200)
        mock_install_info.json.return_value = {"account": {"type": "User", "login": "octocat"}}
        mock_access_token = MagicMock(status_code=201)
        mock_access_token.json.return_value = {
            "token": "ghs_install_token",
            "expires_at": "2099-01-01T00:00:00Z",
            "repository_selection": "selected",
        }
        mock_client_request.side_effect = [mock_install_info, mock_access_token]

        response = client.get(
            "/integrations/github/callback/",
            {
                "installation_id": "12345",
                "code": "oauth-code-abc",
                "setup_action": "install",
                "state": forged_state,
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_link_success=1" in response["Location"]
        # Personal install exchanges the code without the OAuth redirect_uri — proving the personal path ran.
        mock_user_from_code.assert_called_once_with("oauth-code-abc")
        # The forged team `next` created no team integration; only the user's personal one exists.
        assert not Integration.objects.filter(team=self.team, kind="github").exists()
        assert UserIntegration.objects.filter(user=self.user, kind="github", integration_id="12345").exists()

    @patch("posthog.models.integration.github.GitHubIntegration.client_request")
    def test_personal_github_setup_update_redirects_to_personal_settings(self, mock_client_request, client: HttpClient):
        client.force_login(self.user)
        UserIntegration.objects.create(
            user=self.user,
            kind="github",
            integration_id="12345",
            config={"installation_id": "12345", "repository_selection": "selected"},
            sensitive_config={"access_token": "ghs_old", "user_access_token": "gho_user"},
        )
        mock_install_info = MagicMock(status_code=200)
        mock_install_info.json.return_value = {
            "account": {"type": "User", "login": "octocat"},
        }
        mock_access_token = MagicMock(status_code=201)
        mock_access_token.json.return_value = {
            "token": "ghs_install_token",
            "expires_at": "2099-01-01T00:00:00Z",
            "repository_selection": "all",
        }
        mock_client_request.side_effect = [mock_install_info, mock_access_token]

        response = client.get(
            "/integrations/github/callback/",
            {"installation_id": "12345", "setup_action": "update"},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_link_success=1" in response["Location"]
        assert "user-personal-integrations" in response["Location"]
        assert "github_setup_error" not in response["Location"]
        assert "project-integrations" not in response["Location"]

        integration = UserIntegration.objects.get(user=self.user, integration_id="12345")
        assert integration.config["repository_selection"] == "all"
        assert integration.sensitive_config["access_token"] == "ghs_install_token"
        assert integration.sensitive_config["user_access_token"] == "gho_user"

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_team_github_setup_update_without_state_redirects_to_project_integrations(
        self, mock_refresh, client: HttpClient
    ):
        client.force_login(self.user)
        mock_refresh.return_value = self._team_github_integration()

        response = client.get(
            "/integrations/github/callback/",
            {"installation_id": "12345", "setup_action": "update"},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert f"project/{self.team.pk}/integrations/github" in response["Location"]
        assert "integration_id=" in response["Location"]
        assert "github_setup_error" not in response["Location"]
        mock_refresh.assert_called_once_with("12345", self.team.pk, self.user)

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_update_setup_action_via_callback_redirects_successfully(self, mock_refresh, client: HttpClient):
        client.force_login(self.user)
        mock_refresh.return_value = self._team_github_integration(installation_id="98797544")
        next_path = f"/project/{self.team.pk}/settings/environment-integrations"
        state_token = "ad89fbef5ced409fa055f4918b4a06b664f938506ed7aa8007cdc6cfd819be1055"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path or None,
            ),
        )

        response = client.get(
            "/integrations/github/callback/",
            {
                "installation_id": "98797544",
                "code": "5e9f6928598ebb891367",
                "setup_action": "update",
                "state": urlencode({"next": next_path, "token": state_token}),
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_setup_error" not in response["Location"]
        assert "integration_id=" in response["Location"]
        mock_refresh.assert_called_once()

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_prepare_callback_update_without_state_redirects_to_account_connected(
        self, mock_refresh, client: HttpClient
    ):
        client.force_login(self.user)
        mock_refresh.return_value = self._team_github_integration()
        next_path = (
            f"/account-connected/github-integration?provider=github&project_id={self.team.pk}&connect_from=posthog_code"
        )
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token="prepare-token",
                flow=FlowKind.TEAM_UPDATE,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path or None,
            ),
        )

        response = client.get(
            "/integrations/github/callback/",
            {"installation_id": "12345", "setup_action": "update"},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "account-connected/github-integration" in response["Location"]
        assert "integration_id=" in response["Location"]
        mock_refresh.assert_called_once()

    @pytest.mark.parametrize("callback_installation_id,expect_error", [("12345", False), ("99999", True)])
    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_team_update_callback_binds_seeded_installation_id(
        self, mock_refresh, callback_installation_id, expect_error, client: HttpClient
    ):
        client.force_login(self.user)
        mock_refresh.return_value = self._team_github_integration(installation_id="12345")
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token="prepare-token",
                flow=FlowKind.TEAM_UPDATE,
                user_id=self.user.id,
                team_id=self.team.pk,
                installation_id="12345",
            ),
        )

        response = client.get(
            "/integrations/github/callback/",
            {"installation_id": callback_installation_id, "setup_action": "update"},
        )

        assert response.status_code == status.HTTP_302_FOUND
        if expect_error:
            assert "github_setup_error=invalid_state" in response["Location"]
            assert not Integration.objects.filter(team=self.team, integration_id=callback_installation_id).exists()
        else:
            assert "github_setup_error" not in response["Location"]
            assert "integration_id=" in response["Location"]

    def test_install_callback_without_state_redirects_invalid_state(self, client: HttpClient):
        client.force_login(self.user)
        next_path = f"/project/{self.team.pk}/integrations/github"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token="valid-token",
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path,
            ),
        )

        response = client.get(
            "/integrations/github/callback/",
            {"installation_id": "12345", "code": "oauth-code-abc", "setup_action": "install"},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_setup_error=invalid_state" in response["Location"]

    @patch("posthog.api.github_callback.team_services.build_team_github_oauth_authorize_url")
    def test_orphan_installation_update_redirects_to_oauth(self, mock_build_oauth_url, client: HttpClient):
        mock_build_oauth_url.return_value = "https://github.com/login/oauth/authorize?client_id=test"
        client.force_login(self.user)
        next_path = f"/project/{self.team.pk}/integrations/github"
        state_token = "orphan-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path,
            ),
        )

        response = client.get(
            "/integrations/github/callback/",
            {
                "installation_id": "99999",
                "setup_action": "update",
                "state": urlencode({"next": next_path, "token": state_token}),
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert response["Location"].startswith("https://github.com/login/oauth/authorize")
        mock_build_oauth_url.assert_called_once()

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_admin_links_existing_org_installation_without_personal_github(self, mock_from_install, client: HttpClient):
        # A GitHub App installs once per org, so a second project hits the Setup URL with
        # setup_action=update and no OAuth code. A team admin must be able to complete that link
        # off the installation already connected to a sibling team, without a personal GitHub link.
        sibling = Team.objects.create(organization=self.organization, name="Sibling Team")
        Integration.objects.create(
            team=sibling,
            kind="github",
            integration_id="12345",
            config={"installation_id": "12345", "connecting_user_github_login": "owneruser"},
            sensitive_config={"access_token": "ghs_sibling"},
        )
        # self.user is an org admin with no UserIntegration (personal GitHub link).
        assert not UserIntegration.objects.filter(user=self.user, kind="github").exists()
        mock_from_install.side_effect = lambda *args, **kwargs: self._team_github_integration()

        client.force_login(self.user)
        next_path = f"/project/{self.team.pk}/integrations/github"
        state_token = "link-existing-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path,
            ),
        )

        response = client.get(
            "/integrations/github/callback/",
            {
                "installation_id": "12345",
                "setup_action": "update",
                "state": urlencode({"next": next_path, "token": state_token}),
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_setup_error" not in response["Location"]
        assert Integration.objects.filter(team=self.team, kind="github", integration_id="12345").exists()

    def test_authorize_link_existing_requires_personal_github_for_non_admin(self):
        # The admin bypass must not leak to plain members: without team admin access and without a
        # personal GitHub link, linking an existing installation still demands the personal token.
        member = User.objects.create_and_join(
            self.organization, "member-linker@posthog.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        with pytest.raises(ValidationError) as exc_info:
            authorize_link_existing_installation(user=member, team=self.team, source_installation_id="12345")
        codes = exc_info.value.get_codes()
        assert isinstance(codes, list) and GITHUB_LINK_EXISTING_ERROR_PERSONAL_GITHUB_REQUIRED in codes

    @patch("posthog.models.integration.github.GitHubIntegration.verify_user_installation_access", return_value=True)
    def test_authorize_link_existing_proves_non_admin_access_with_personal_oauth_token(self, mock_verify):
        # The proof must run on the user-to-server OAuth token, not the installation-scoped
        # access_token: /user/installations/{id}/repositories authenticates as the user, and an
        # installation token from a different installation would fail for a legitimate member.
        member = User.objects.create_and_join(
            self.organization, "member-linker@posthog.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        self._personal_github_integration(member)

        authorize_link_existing_installation(user=member, team=self.team, source_installation_id="12345")

        mock_verify.assert_called_once_with("12345", "gho_personal_token")

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_link_existing_auto_resolves_single_org_installation(self, mock_from_install):
        # The one-click "Link existing installation" UI sends no source_team_id / installation_id;
        # the service must resolve the org's single existing installation and link it to this team.
        sibling = Team.objects.create(organization=self.organization, name="Sibling Team")
        Integration.objects.create(
            team=sibling,
            kind="github",
            integration_id="12345",
            config={"installation_id": "12345"},
            sensitive_config={"access_token": "ghs_sibling"},
        )
        mock_from_install.side_effect = lambda *args, **kwargs: self._team_github_integration()

        result = link_existing_team_github_integration(
            user=self.user,
            organization=self.organization,
            team_id=self.team.pk,
            source_team_id=None,
            installation_id_param=None,
        )

        assert result is not None
        assert mock_from_install.call_args.args[0] == "12345"
        assert mock_from_install.call_args.args[1] == self.team.pk

    @parameterized.expand([("no_installations", []), ("ambiguous_installations", ["111", "222"])])
    def test_link_existing_auto_resolve_rejects_when_not_exactly_one(self, _name, installation_ids):
        # Auto-resolve is only safe when the org has exactly one installation: zero has nothing to
        # link, and multiple is ambiguous, so the caller must disambiguate rather than guess.
        for idx, installation_id in enumerate(installation_ids):
            team = Team.objects.create(organization=self.organization, name=f"Sibling {idx}")
            Integration.objects.create(
                team=team,
                kind="github",
                integration_id=installation_id,
                config={"installation_id": installation_id},
                sensitive_config={"access_token": "ghs_sibling"},
            )
        with pytest.raises(ValidationError):
            link_existing_team_github_integration(
                user=self.user,
                organization=self.organization,
                team_id=self.team.pk,
                source_team_id=None,
                installation_id_param=None,
            )

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_link_existing_with_installation_id_disambiguates_multiple(self, mock_from_install):
        # With more than one org installation, auto-resolve is ambiguous; passing the chosen
        # installation_id must link that specific installation instead of raising.
        for installation_id in ("111", "222"):
            team = Team.objects.create(organization=self.organization, name=f"Sibling {installation_id}")
            Integration.objects.create(
                team=team,
                kind="github",
                integration_id=installation_id,
                config={"installation_id": installation_id},
                sensitive_config={"access_token": "ghs_sibling"},
            )
        mock_from_install.side_effect = lambda *args, **kwargs: self._team_github_integration()

        result = link_existing_team_github_integration(
            user=self.user,
            organization=self.organization,
            team_id=self.team.pk,
            source_team_id=None,
            installation_id_param="222",
        )

        assert result is not None
        assert mock_from_install.call_args.args[0] == "222"
        assert mock_from_install.call_args.args[1] == self.team.pk

    def test_list_org_github_installations_dedupes_and_excludes_target_team(self):
        # The picker lists one entry per distinct installation_id in the org, excluding the target
        # team's own installation, with account metadata for display.
        self._team_github_integration(installation_id="999")
        first = Team.objects.create(organization=self.organization, name="Org Project")
        Integration.objects.create(
            team=first,
            kind="github",
            integration_id="111",
            config={"installation_id": "111", "account": {"name": "acme", "type": "Organization"}},
            sensitive_config={"access_token": "ghs_a"},
        )
        # A second project on the same installation must collapse into a single entry.
        second = Team.objects.create(organization=self.organization, name="Other Project")
        Integration.objects.create(
            team=second,
            kind="github",
            integration_id="111",
            config={"installation_id": "111", "account": {"name": "acme", "type": "Organization"}},
            sensitive_config={"access_token": "ghs_a2"},
        )

        installations = list_org_github_installations(
            user=self.user, organization=self.organization, exclude_team_id=self.team.pk
        )

        assert [installation["installation_id"] for installation in installations] == ["111"]
        assert installations[0]["account_name"] == "acme"
        assert installations[0]["account_type"] == "Organization"
        assert installations[0]["source_team_id"] == first.pk
        assert installations[0]["source_team_name"] == "Org Project"

    @parameterized.expand([("missing", None), ("placeholder", "111")])
    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_list_org_github_installations_uses_id_fallback_without_fetching_names(
        self, _name, account_name, mock_client_request
    ):
        sibling = Team.objects.create(organization=self.organization, name="Org Project")
        Integration.objects.create(
            team=sibling,
            kind="github",
            integration_id="111",
            config={
                "installation_id": "111",
                "account": {"name": account_name, "type": "Organization"},
                "connecting_user_github_login": "synthetic-connector",
            },
            sensitive_config={"access_token": "synthetic-installation-token"},
        )

        installations = list_org_github_installations(
            user=self.user, organization=self.organization, exclude_team_id=self.team.pk
        )

        assert installations[0]["account_name"] is None
        assert installations[0]["account_type"] == "Organization"
        assert installations[0]["source_team_name"] == "Org Project"
        mock_client_request.assert_not_called()

    def _org_member_with_access_control(self) -> User:
        self.organization.available_product_features = [
            {"key": AvailableFeature.ACCESS_CONTROL, "name": AvailableFeature.ACCESS_CONTROL},
        ]
        self.organization.save()
        return User.objects.create_and_join(
            self.organization, "outsider@posthog.com", "test", level=OrganizationMembership.Level.MEMBER
        )

    def _sibling_github_integration(self, name: str, installation_id: str, private: bool = False) -> Integration:
        team = Team.objects.create(organization=self.organization, name=name)
        if private:
            AccessControl.objects.create(team=team, resource="project", resource_id=str(team.id), access_level="none")
        return Integration.objects.create(
            team=team,
            kind="github",
            integration_id=installation_id,
            config={"installation_id": installation_id, "account": {"name": name, "type": "Organization"}},
            sensitive_config={"access_token": f"ghs_{installation_id}"},
        )

    def _personal_github_integration(self, user: User, github_login: str = "personaluser") -> UserIntegration:
        # No expiry timestamps in config: `get_usable_user_access_token` then returns this token
        # directly without a refresh network call, matching a freshly-linked personal integration.
        return UserIntegration.objects.create(
            user=user,
            kind="github",
            integration_id="55555",
            config={"github_user": {"login": github_login, "id": 1}},
            sensitive_config={"user_access_token": "gho_personal_token"},
        )

    def test_link_existing_rejects_installation_from_inaccessible_source_project(self):
        # A user who admins the target project but is locked out of a private sibling must not be able
        # to discover or reuse that sibling's installation — target-team admin is not access to the
        # source project. Without the source-team access boundary this both leaks the installation in
        # the picker and links its repositories into the target.
        member = self._org_member_with_access_control()
        self._sibling_github_integration("Private Project", "777", private=True)

        installations = list_org_github_installations(
            user=member, organization=self.organization, exclude_team_id=self.team.pk
        )
        assert installations == []

        with pytest.raises(ValidationError) as exc_info:
            link_existing_team_github_integration(
                user=member,
                organization=self.organization,
                team_id=self.team.pk,
                source_team_id=None,
                installation_id_param="777",
            )
        codes = exc_info.value.get_codes()
        assert isinstance(codes, list) and GITHUB_LINK_EXISTING_ERROR_ORPHAN_INSTALLATION in codes

    @patch("posthog.models.integration.github.GitHubIntegration.verify_user_installation_access", return_value=True)
    def test_link_existing_never_adopts_installation_linked_to_inaccessible_project(self, mock_verify):
        # Personal GitHub access must not override the project access boundary: an installation
        # linked to a private sibling isn't an orphan, so adoption must not even be attempted,
        # however legitimate the caller's GitHub-side access to it is.
        member = self._org_member_with_access_control()
        self._personal_github_integration(member)
        self._sibling_github_integration("Private Project", "777", private=True)

        with pytest.raises(ValidationError) as exc_info:
            link_existing_team_github_integration(
                user=member,
                organization=self.organization,
                team_id=self.team.pk,
                source_team_id=None,
                installation_id_param="777",
            )

        codes = exc_info.value.get_codes()
        assert isinstance(codes, list) and GITHUB_LINK_EXISTING_ERROR_ORPHAN_INSTALLATION in codes
        mock_verify.assert_not_called()
        assert not Integration.objects.filter(team=self.team, kind="github", integration_id="777").exists()

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_link_existing_links_installation_also_held_by_an_inaccessible_project(self, mock_from_install):
        # One installation shared by a private project and an accessible one. Resolving the source
        # across the whole org and only then checking access would settle on the private project's
        # lower-id row and reject an installation the picker just offered.
        member = self._org_member_with_access_control()
        self._sibling_github_integration("Private Project", "111", private=True)
        self._sibling_github_integration("Shared Project", "111")
        mock_from_install.side_effect = lambda *args, **kwargs: self._team_github_integration(installation_id="111")

        installations = list_org_github_installations(
            user=member, organization=self.organization, exclude_team_id=self.team.pk
        )
        assert [installation["installation_id"] for installation in installations] == ["111"]

        link_existing_team_github_integration(
            user=member,
            organization=self.organization,
            team_id=self.team.pk,
            source_team_id=None,
            installation_id_param="111",
        )
        assert mock_from_install.call_args.args[0] == "111"

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_auto_resolve_ignores_installations_the_user_cannot_access(self, mock_from_install):
        # The picker offers exactly one installation, so the UI sends the one-click empty payload.
        # Counting installations the caller can't see would call that ambiguous and dead-end the very
        # flow the picker exists to unblock.
        member = self._org_member_with_access_control()
        self._sibling_github_integration("Private Project", "111", private=True)
        self._sibling_github_integration("Shared Project", "222")
        mock_from_install.side_effect = lambda *args, **kwargs: self._team_github_integration(installation_id="222")

        installations = list_org_github_installations(
            user=member, organization=self.organization, exclude_team_id=self.team.pk
        )
        assert [installation["installation_id"] for installation in installations] == ["222"]

        link_existing_team_github_integration(
            user=member,
            organization=self.organization,
            team_id=self.team.pk,
            source_team_id=None,
            installation_id_param=None,
        )
        assert mock_from_install.call_args.args[0] == "222"

    def test_cross_user_state_rejected_on_unified_callback(self, client: HttpClient):
        # State tokens are bound to a user via the pending-pointer cache key.
        # Another admin in the same team must not be able to finish a callback
        # by submitting the victim's state token.
        attacker = User.objects.create_and_join(
            self.organization, "attacker@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )
        next_path = f"/project/{self.team.pk}/integrations/github"
        state_token = "victim-token"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token=state_token,
                flow=FlowKind.TEAM_INSTALL,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path,
            ),
        )

        client.force_login(attacker)
        response = client.get(
            "/integrations/github/callback/",
            {
                "installation_id": "12345",
                "code": "oauth-code-abc",
                "setup_action": "install",
                "state": urlencode({"next": next_path, "token": state_token}),
            },
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "github_setup_error=invalid_state" in response["Location"]

    @pytest.mark.parametrize("stored_installation_id", [12345, "12345"])
    @pytest.mark.parametrize("client_ip", ["203.0.113.4", "198.51.100.7"])
    @pytest.mark.parametrize("with_state", [False, True])
    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_team_update_heuristic_finds_existing_integration_regardless_of_jsonb_id_type(
        self, mock_refresh, stored_installation_id, client_ip: str, with_state: bool, client: HttpClient
    ):
        # ``config.installation_id`` has historically been written as either a
        # JSONB number or string; the update-without-state heuristic must match
        # either (it previously raised ``MultipleObjectsReturned`` when mixed).
        client.force_login(self.user)
        existing = Integration.objects.create(
            team=self.team,
            kind="github",
            integration_id="12345",
            config={"installation_id": stored_installation_id},
            sensitive_config={"access_token": "ghs_test"},
        )
        mock_refresh.return_value = existing
        OrganizationIPRestrictions.objects.create(organization=self.organization, ip_restrictions=["203.0.113.0/24"])
        selected, _, selected_team = Organization.objects.bootstrap(self.user, name="Other organization")
        self.user.current_organization = selected
        self.user.current_team = selected_team
        self.user.save(update_fields=["current_organization", "current_team"])

        payload = {"installation_id": "12345", "setup_action": "update"}
        if with_state:
            store_unified_authorize_state(
                GitHubAuthorizeState(
                    token="example-update-token",
                    flow=FlowKind.TEAM_UPDATE,
                    user_id=self.user.id,
                    team_id=self.team.pk,
                    installation_id="12345",
                )
            )
            payload["state"] = urlencode({"token": "example-update-token"})
        response = client.get("/integrations/github/callback/", payload, REMOTE_ADDR=client_ip)

        if client_ip == "198.51.100.7":
            assert response.status_code == status.HTTP_403_FORBIDDEN
            mock_refresh.assert_not_called()
            retained = IntegrationManager.github.oauth.get(self.team.id, existing.id)
            assert retained.sensitive_config["access_token"] == "ghs_test"
            response = client.get("/integrations/github/callback/", payload, REMOTE_ADDR="203.0.113.4")
        assert response.status_code == status.HTTP_302_FOUND
        assert "github_setup_error" not in response["Location"]
        assert f"integration_id={existing.id}" in response["Location"]

    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_team_prepare_callback_update_wins_when_personal_integration_also_exists(
        self, mock_refresh, client: HttpClient
    ):
        client.force_login(self.user)
        team_integration = self._team_github_integration()
        UserIntegration.objects.create(
            user=self.user,
            kind="github",
            integration_id="12345",
            config={"installation_id": "12345"},
            sensitive_config={"access_token": "ghs_old", "user_access_token": "gho_user"},
        )
        next_path = f"/project/{self.team.pk}/settings/environment-integrations"
        store_unified_authorize_state(
            GitHubAuthorizeState(
                token="team-update-token",
                flow=FlowKind.TEAM_UPDATE,
                user_id=self.user.id,
                team_id=self.team.pk,
                next_url=next_path,
            ),
        )
        mock_refresh.return_value = team_integration

        response = client.get(
            "/integrations/github/callback/",
            {"installation_id": "12345", "setup_action": "update"},
        )

        assert response.status_code == status.HTTP_302_FOUND
        assert "environment-integrations" in response["Location"]
        assert "user-personal-integrations" not in response["Location"]
        assert "github_link_success" not in response["Location"]
        assert f"integration_id={team_integration.id}" in response["Location"]
        mock_refresh.assert_called_once()

    @patch("posthog.models.integration.github.GitHubIntegration.verify_user_installation_access", return_value=True)
    @patch("posthog.models.integration.github.GitHubIntegration.integration_from_installation_id")
    def test_link_existing_adopts_orphan_installation_with_personal_github_proof(self, mock_from_install, mock_verify):
        # No PostHog team anywhere has installation "424242" linked, so it's a true orphan: installed
        # on GitHub but never round-tripped through PostHog's callback. Proving personal access to it
        # must create the team integration instead of raising the old unconditional orphan error.
        self._personal_github_integration(self.user)
        mock_from_install.side_effect = lambda *args, **kwargs: self._team_github_integration(installation_id="424242")

        result = link_existing_team_github_integration(
            user=self.user,
            organization=self.organization,
            team_id=self.team.pk,
            source_team_id=None,
            installation_id_param="424242",
        )

        assert result is not None
        assert mock_from_install.call_args.args[0] == "424242"
        assert mock_from_install.call_args.args[1] == self.team.pk
        mock_verify.assert_called_once_with("424242", "gho_personal_token", require_installation_owner=True)
        integration = Integration.objects.get(team=self.team, kind="github", integration_id="424242")
        assert integration.config["connecting_user_github_login"] == "personaluser"

    @patch("posthog.models.integration.github.GitHubIntegration.verify_user_installation_access", return_value=False)
    def test_link_existing_adoption_rejects_when_verification_fails(self, _mock_verify):
        self._personal_github_integration(self.user)

        with pytest.raises(ValidationError) as exc_info:
            link_existing_team_github_integration(
                user=self.user,
                organization=self.organization,
                team_id=self.team.pk,
                source_team_id=None,
                installation_id_param="424242",
            )

        codes = exc_info.value.get_codes()
        assert isinstance(codes, list) and "installation_access_denied" in codes
        assert not Integration.objects.filter(kind="github", integration_id="424242").exists()

    @patch(
        "posthog.models.integration.github.GitHubIntegration.verify_user_installation_access",
        side_effect=requests.RequestException("boom"),
    )
    def test_link_existing_adoption_rejects_when_verification_errors(self, _mock_verify):
        self._personal_github_integration(self.user)

        with pytest.raises(ValidationError):
            link_existing_team_github_integration(
                user=self.user,
                organization=self.organization,
                team_id=self.team.pk,
                source_team_id=None,
                installation_id_param="424242",
            )

        assert not Integration.objects.filter(kind="github", integration_id="424242").exists()

    @parameterized.expand([("member",), ("admin",)])
    def test_link_existing_adoption_requires_personal_github_regardless_of_admin(self, role):
        # Adoption needs both gates: project admin (a new installation entering the org is a
        # first-time connect, same bar as the setup callback) and personal GitHub proof (admin on
        # the PostHog side proves nothing about GitHub). A member fails the admin gate outright;
        # an admin without a personal link still fails the proof gate.
        if role == "admin":
            user = self.user
            expected_code = GITHUB_LINK_EXISTING_ERROR_PERSONAL_GITHUB_REQUIRED
        else:
            user = User.objects.create_and_join(
                self.organization, "adoption-member@posthog.com", "test", level=OrganizationMembership.Level.MEMBER
            )
            expected_code = "github_adoption_admin_required"
        assert not UserIntegration.objects.filter(user=user, kind="github").exists()

        with pytest.raises(ValidationError) as exc_info:
            link_existing_team_github_integration(
                user=user,
                organization=self.organization,
                team_id=self.team.pk,
                source_team_id=None,
                installation_id_param="424242",
            )

        codes = exc_info.value.get_codes()
        assert isinstance(codes, list) and expected_code in codes
        assert not Integration.objects.filter(kind="github", integration_id="424242").exists()

    @patch("posthog.models.integration.github.GitHubIntegration.verify_user_installation_access", return_value=True)
    def test_link_existing_adoption_refuses_member_even_with_valid_github_proof(self, mock_verify):
        # Valid personal GitHub access must not let a plain member introduce a new installation to
        # the org: unlike the create/update flows, adoption has no GitHub-side gate on who submits
        # the installation id, so the project-admin requirement is what stands in for it.
        member = User.objects.create_and_join(
            self.organization, "proof-member@posthog.com", "test", level=OrganizationMembership.Level.MEMBER
        )
        self._personal_github_integration(member)

        with pytest.raises(ValidationError) as exc_info:
            link_existing_team_github_integration(
                user=member,
                organization=self.organization,
                team_id=self.team.pk,
                source_team_id=None,
                installation_id_param="424242",
            )

        codes = exc_info.value.get_codes()
        assert isinstance(codes, list) and "github_adoption_admin_required" in codes
        mock_verify.assert_not_called()
        assert not Integration.objects.filter(kind="github", integration_id="424242").exists()

    @patch("posthog.api.github_callback.personal_state.github_request")
    def test_available_installations_includes_adoptable_and_dedupes_sibling(self, mock_request):
        # The picker must offer both kinds of installation together: ones already linked to a
        # sibling project (source_team_id set) and ones only visible via the user's personal GitHub
        # link (source_team_id null). A personal installation that's already a sibling entry must
        # not be listed twice.
        sibling = self._sibling_github_integration("Acme Org", "111")
        self._personal_github_integration(self.user)
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "installations": [
                {"id": 111, "account": {"login": "Acme Org", "type": "Organization"}},
                {"id": 222, "account": {"login": "coderabbitai", "type": "Organization"}},
            ]
        }
        mock_request.return_value = mock_response

        installations = list_org_github_installations(
            user=self.user, organization=self.organization, exclude_team_id=self.team.pk
        )

        by_id = {installation["installation_id"]: installation for installation in installations}
        assert set(by_id.keys()) == {"111", "222"}
        assert by_id["111"]["source_team_id"] == sibling.team_id
        assert by_id["222"]["source_team_id"] is None
        assert by_id["222"]["source_team_name"] is None
        assert by_id["222"]["account_name"] == "coderabbitai"
        assert by_id["222"]["account_type"] == "Organization"

    @pytest.mark.parametrize("fetch_error", [requests.RequestException("boom"), GitHubEgressBudgetExhausted()])
    @patch("posthog.api.github_callback.personal_state.github_request")
    def test_available_installations_degrades_to_sibling_only_when_personal_fetch_fails(
        self, mock_request, fetch_error
    ):
        # A stale personal token, a GitHub outage, or our own exhausted egress budget must not
        # break the sibling-only listing that already worked before adoption existed.
        mock_request.side_effect = fetch_error
        sibling = self._sibling_github_integration("Acme Org", "111")
        self._personal_github_integration(self.user)

        installations = list_org_github_installations(
            user=self.user, organization=self.organization, exclude_team_id=self.team.pk
        )

        assert [installation["installation_id"] for installation in installations] == ["111"]
        assert installations[0]["source_team_id"] == sibling.team_id

    @patch("posthog.api.github_callback.personal_state.UserGitHubIntegration.get_usable_user_access_token")
    def test_usable_personal_github_token_falls_back_to_older_link(self, mock_get_token):
        # The newest personal link can hold stale credentials while an older one still refreshes.
        mock_get_token.side_effect = [requests.RequestException("stale"), "gho_older_token"]
        self._personal_github_integration(self.user)
        older = UserIntegration.objects.create(
            user=self.user,
            kind="github",
            integration_id="66666",
            config={"github_user": {"login": "personaluser", "id": 1}},
            sensitive_config={"user_access_token": "gho_older_token"},
        )
        older.created_at = older.created_at - timedelta(days=30)
        older.save(update_fields=["created_at"])

        assert usable_personal_github_token(self.user) == "gho_older_token"
        assert mock_get_token.call_count == 2

    @patch("posthog.models.integration.github.GitHubIntegration.verify_user_installation_access", return_value=True)
    def test_link_existing_rejects_leading_zero_installation_id(self, mock_verify):
        # "0111" would miss the string-equality check against the stored "111" and fall through to
        # adoption of an installation a private sibling already holds, so it must fail validation.
        member = self._org_member_with_access_control()
        self._personal_github_integration(member)
        self._sibling_github_integration("Private Project", "111", private=True)

        with pytest.raises(ValidationError, match="Invalid installation_id"):
            link_existing_team_github_integration(
                user=member,
                organization=self.organization,
                team_id=self.team.pk,
                source_team_id=None,
                installation_id_param="0111",
            )

        mock_verify.assert_not_called()

    @patch("posthog.api.github_callback.personal_state.github_request")
    def test_available_installations_never_advertises_installation_linked_to_inaccessible_project(self, mock_request):
        # Personal GitHub access to an installation must not surface a private sibling's install in
        # the picker — that would advertise an adoption link_existing then has to refuse.
        member = self._org_member_with_access_control()
        self._personal_github_integration(member)
        self._sibling_github_integration("Private Project", "777", private=True)
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "installations": [{"id": 777, "account": {"login": "Private Org", "type": "Organization"}}]
        }
        mock_request.return_value = mock_response

        installations = list_org_github_installations(
            user=member, organization=self.organization, exclude_team_id=self.team.pk
        )

        assert installations == []

    @patch("posthog.api.github_callback.personal_state.github_request", side_effect=requests.RequestException("boom"))
    def test_available_installations_endpoint_still_reports_connected_when_fetch_fails(
        self, _mock_request, client: HttpClient
    ):
        # Pins today's behavior on a transient GitHub failure: the personal link still reports
        # connected while adoptable entries are silently absent, so the UI shows no hint. If this
        # changes, it should be to surface the failed check, not to flip connected to false.
        client.force_login(self.user)
        self._personal_github_integration(self.user)
        self._sibling_github_integration("Acme Org", "111")

        response = client.get(f"/api/environments/{self.team.pk}/integrations/github/available_installations/")

        assert response.status_code == status.HTTP_200_OK
        payload = response.json()
        assert payload["personal_github_connected"] is True
        assert [entry["installation_id"] for entry in payload["installations"]] == ["111"]

    @pytest.mark.parametrize("connected", [True, False])
    @patch("posthog.api.github_callback.personal_state.github_request")
    def test_available_installations_endpoint_reports_personal_github_connected(
        self, mock_request, connected, client: HttpClient
    ):
        # Wiring guard: the service-level tests above prove the merge/degrade logic; this proves the
        # viewset actually surfaces `personal_github_connected` in the response.
        client.force_login(self.user)
        if connected:
            self._personal_github_integration(self.user)
        mock_response = MagicMock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"installations": []}
        mock_request.return_value = mock_response

        response = client.get(f"/api/environments/{self.team.pk}/integrations/github/available_installations/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["personal_github_connected"] is connected


class TestStripeIntegration:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    def _create_stripe_integration(self) -> Integration:
        return Integration.objects.create(
            team=self.team,
            kind="stripe",
            config={"account_name": "Test Business (acct_123)"},
            sensitive_config={"access_token": "sk_live_test123"},
            integration_id="acct_123",
            created_by=self.user,
        )

    @patch("posthog.api.integration.StripeIntegration")
    def test_destroy_calls_clear_posthog_secrets(self, MockStripeIntegration, client: HttpClient):
        integration = self._create_stripe_integration()
        mock_instance = MagicMock()
        MockStripeIntegration.return_value = mock_instance

        client.force_login(self.user)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        MockStripeIntegration.assert_called_once()
        mock_instance.clear_posthog_secrets.assert_called_once()
        assert not Integration.objects.filter(id=integration.id).exists()

    @patch("posthog.api.integration.StripeIntegration")
    def test_destroy_still_deletes_when_clear_secrets_fails(self, MockStripeIntegration, client: HttpClient):
        integration = self._create_stripe_integration()
        mock_instance = MagicMock()
        mock_instance.clear_posthog_secrets.side_effect = Exception("Stripe API error")
        MockStripeIntegration.return_value = mock_instance

        client.force_login(self.user)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=integration.id).exists()

    @patch("posthog.api.integration.OauthIntegration")
    @patch("posthog.api.integration.StripeIntegration")
    def test_destroy_typed_in_row_skips_provider_teardown(
        self, MockStripeIntegration, MockOauthIntegration, client: HttpClient
    ):
        integration = Integration.objects._with_auth(ANY_AUTH_TYPE).create(
            team=self.team,
            kind="stripe",
            integration_id="typed-in",
            config={"auth_type": "token"},
            sensitive_config={"api_key": "sk_test_not_a_real_key"},
            created_by=self.user,
        )
        MockOauthIntegration.supported_kinds = ["stripe"]

        client.force_login(self.user)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        MockStripeIntegration.assert_not_called()
        MockOauthIntegration.assert_not_called()
        assert not Integration.objects._with_auth(ANY_AUTH_TYPE).filter(id=integration.id).exists()

    def test_destroy_non_stripe_does_not_call_clear_secrets(self, client: HttpClient):
        integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            config={"authed_user": {"id": "U123"}},
            sensitive_config={"access_token": "xoxb-test"},
            created_by=self.user,
        )

        client.force_login(self.user)
        with patch("posthog.api.integration.StripeIntegration") as MockStripeIntegration:
            response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        MockStripeIntegration.assert_not_called()
        assert not Integration.objects.filter(id=integration.id).exists()

    @pytest.fixture()
    def stripe_settings(self, settings):
        settings.STRIPE_APP_CLIENT_ID = "ca_test123"
        settings.STRIPE_APP_SECRET_KEY = "sk_test_secret"
        settings.STRIPE_SIGNING_SECRET = "whsec_test_signing"
        return settings

    def _make_install_signature(
        self, state: str, user_id: str, account_id: str, secret: str = "whsec_test_signing"
    ) -> str:
        """Build a valid t=...,v1=... header for a marketplace install callback."""
        ts = int(time.time())
        payload = json.dumps(
            {"state": state, "user_id": user_id, "account_id": account_id},
            separators=(",", ":"),
        )
        signed = f"{ts}.{payload}".encode()
        digest = hmac.new(secret.encode("utf-8"), signed, hashlib.sha256).hexdigest()
        return f"t={ts},v1={digest}"

    @patch("posthog.api.integration.StripeIntegration")
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_create_calls_write_posthog_secrets(
        self, mock_oauth_response, MockStripeIntegration, stripe_settings, client: HttpClient
    ):
        created_integration = self._create_stripe_integration()
        mock_oauth_response.return_value = created_integration
        mock_instance = MagicMock()
        MockStripeIntegration.return_value = mock_instance

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "stripe", "config": {"code": "oauth_code_123"}},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        MockStripeIntegration.assert_called_once_with(created_integration)
        mock_instance.write_posthog_secrets.assert_called_once_with(self.team.pk, self.user)

    @pytest.mark.parametrize(
        "caller,expected_status,refusal",
        [
            ("integration_write_key", status.HTTP_403_FORBIDDEN, "query:read"),
            ("stripe_scopes_key", status.HTTP_201_CREATED, None),
            ("id_jag", status.HTTP_403_FORBIDDEN, "outlives it"),
            ("impersonation", status.HTTP_403_FORBIDDEN, "impersonating"),
            ("consented_oauth_grant", status.HTTP_201_CREATED, None),
            ("server_minted_oauth_token", status.HTTP_403_FORBIDDEN, "outlives it"),
            ("connection_forward", status.HTTP_403_FORBIDDEN, "outlives it"),
        ],
    )
    @patch("posthog.api.integration.StripeIntegration")
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_stripe_connect_only_from_a_caller_that_covers_the_token_stripe_receives(
        self,
        mock_oauth_response,
        MockStripeIntegration,
        caller: str,
        expected_status: int,
        refusal: str | None,
        stripe_settings,
        client: HttpClient,
    ):
        MockStripeIntegration.SCOPES = StripeIntegration.SCOPES
        mock_oauth_response.return_value = self._create_stripe_integration()
        stripe_scopes = ["integration:write", *StripeIntegration.SCOPES.split()]
        headers: dict[str, Any] = {}
        if caller == "id_jag":
            token = id_jag_access_token(self.user, self.organization, " ".join(["project:read", *stripe_scopes]))
            headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"}
        elif caller in ("consented_oauth_grant", "server_minted_oauth_token", "connection_forward"):
            app = OAuthApplication.objects.create(
                name="Test app",
                client_id="stripe_caller_test_app",
                client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
                authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
                redirect_uris="https://example.com/callback",
                algorithm="RS256",
            )
            access_token = OAuthAccessToken.objects.create(
                application=app,
                token="pha_stripe_caller_test",
                user=self.user,
                expires=timezone.now() + timedelta(hours=6),
                scope=" ".join(stripe_scopes),
                scoped_teams=[self.team.pk],
            )
            # A refresh token is the lineage a consent flow leaves; the server mints run tokens without one.
            if caller != "server_minted_oauth_token":
                OAuthRefreshToken.objects.create(
                    application=app, token="phr_stripe_caller_test", user=self.user, access_token=access_token
                )
            headers = {"HTTP_AUTHORIZATION": "Bearer pha_stripe_caller_test"}
            if caller == "connection_forward":
                headers[f"HTTP_{CONNECTION_MARKER_HEADER.upper().replace('-', '_')}"] = "1"
                headers[f"HTTP_{CONNECTION_SCOPES_HEADER.upper().replace('-', '_')}"] = "*"
        elif caller == "impersonation":
            client.force_login(self.user)
            staff = User.objects.create(email="staff@example.com", is_staff=True)
            session = client.session
            session[loginas_settings.USER_SESSION_FLAG] = TimestampSigner().sign(str(staff.pk))
            session.save()
        else:
            key_value = "phx_stripe_scope_test"
            scopes = ["integration:write"] if caller == "integration_write_key" else stripe_scopes
            PersonalAPIKey.objects.create(
                label="Test Key", user=self.user, secure_value=hash_key_value(key_value), scopes=scopes
            )
            headers = {"HTTP_AUTHORIZATION": f"Bearer {key_value}"}

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "stripe", "config": {"code": "oauth_code_123"}},
            content_type="application/json",
            **headers,
        )

        assert response.status_code == expected_status, response.json()
        if refusal:
            assert refusal in response.json()["detail"]
            mock_oauth_response.assert_not_called()
            MockStripeIntegration.return_value.write_posthog_secrets.assert_not_called()

    @patch("posthog.api.integration.StripeIntegration")
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_create_succeeds_when_write_secrets_fails(
        self, mock_oauth_response, MockStripeIntegration, stripe_settings, client: HttpClient
    ):
        created_integration = self._create_stripe_integration()
        mock_oauth_response.return_value = created_integration
        mock_instance = MagicMock()
        mock_instance.write_posthog_secrets.side_effect = Exception("Stripe API error")
        MockStripeIntegration.return_value = mock_instance

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "stripe", "config": {"code": "oauth_code_123"}},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED

    @patch("posthog.api.integration.StripeIntegration")
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_posthog_initiated_oauth_with_state_still_works(
        self, mock_oauth_response, MockStripeIntegration, stripe_settings, client: HttpClient
    ):
        created_integration = self._create_stripe_integration()
        mock_oauth_response.return_value = created_integration
        mock_instance = MagicMock()
        MockStripeIntegration.return_value = mock_instance

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "stripe", "config": {"state": "next=/foo&token=abc123", "code": "oauth_code_123"}},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        mock_instance.write_posthog_secrets.assert_called_once_with(self.team.pk, self.user)

    @patch("posthog.api.integration.StripeIntegration")
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_posthog_initiated_oauth_ignores_marketplace_conflict_guard(
        self, mock_oauth_response, MockStripeIntegration, stripe_settings, client: HttpClient
    ):
        self._create_stripe_integration()
        new_integration = Integration(
            team=self.team,
            kind="stripe",
            integration_id="acct_999",
            config={},
            sensitive_config={},
        )
        mock_oauth_response.return_value = new_integration
        mock_instance = MagicMock()
        MockStripeIntegration.return_value = mock_instance

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "stripe",
                "config": {"state": "next=/foo&token=abc123", "code": "oauth_code_999"},
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        mock_oauth_response.assert_called_once()

    @pytest.mark.parametrize(
        "include_install_signature,expected_event,expected_level,expected_label",
        [
            (False, "stripe.marketplace_install_no_signature", "info", "absent"),
            (True, "stripe.marketplace_install_signature_verified", "info", "verified"),
        ],
    )
    @patch("posthog.api.integration.StripeIntegration")
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_marketplace_callback_logs_signature_state(
        self,
        mock_oauth_response,
        MockStripeIntegration,
        include_install_signature,
        expected_event,
        expected_level,
        expected_label,
        stripe_settings,
        client: HttpClient,
    ):
        mock_oauth_response.return_value = self._create_stripe_integration()
        MockStripeIntegration.return_value = MagicMock()

        config: dict = {
            "code": "oauth_code_123",
            "stripe_user_id": "acct_123",
            "account_id": "acct_123",
            "user_id": "usr_abc",
        }
        if include_install_signature:
            config["install_signature"] = self._make_install_signature(
                state="", user_id="usr_abc", account_id="acct_123"
            )

        counter_labels = {"signature_state": expected_label}
        before = REGISTRY.get_sample_value("stripe_marketplace_install_total", counter_labels) or 0.0

        client.force_login(self.user)
        with capture_logs() as logs:
            response = client.post(
                f"/api/environments/{self.team.pk}/integrations",
                {"kind": "stripe", "config": config},
                content_type="application/json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        entries = [entry for entry in logs if entry["event"] == expected_event]
        assert len(entries) == 1
        assert entries[0]["log_level"] == expected_level
        assert entries[0]["team_id"] == self.team.pk
        assert entries[0]["stripe_user_id"] == "acct_123"
        assert entries[0]["user_id"] == self.user.pk

        after = REGISTRY.get_sample_value("stripe_marketplace_install_total", counter_labels) or 0.0
        assert after - before == 1.0

    @patch("posthog.api.integration.StripeIntegration")
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_posthog_initiated_install_emits_no_marketplace_log(
        self, mock_oauth_response, MockStripeIntegration, stripe_settings, client: HttpClient
    ):
        mock_oauth_response.return_value = self._create_stripe_integration()
        MockStripeIntegration.return_value = MagicMock()

        client.force_login(self.user)
        with capture_logs() as logs:
            response = client.post(
                f"/api/environments/{self.team.pk}/integrations",
                {
                    "kind": "stripe",
                    "config": {"state": "next=/foo&token=abc123", "code": "oauth_code_999"},
                },
                content_type="application/json",
            )

        assert response.status_code == status.HTTP_201_CREATED
        assert not [entry for entry in logs if entry["event"].startswith("stripe.marketplace_install")]

    # The Stripe Apps OAuth flow (used by stripe_api_access_type: oauth) doesn't sign the
    # callback redirect — only the install-link OAuth mechanism emits install_signature.
    # The conflict guard is the defense-in-depth here, not signature verification.
    @pytest.mark.parametrize("include_install_signature", [True, False])
    @patch("posthog.api.integration.StripeIntegration")
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_marketplace_callback_without_state_succeeds(
        self,
        mock_oauth_response,
        MockStripeIntegration,
        include_install_signature,
        stripe_settings,
        client: HttpClient,
    ):
        created_integration = self._create_stripe_integration()
        mock_oauth_response.return_value = created_integration
        mock_instance = MagicMock()
        MockStripeIntegration.return_value = mock_instance

        config: dict = {
            "code": "oauth_code_123",
            "stripe_user_id": "acct_123",
            "account_id": "acct_123",
            "user_id": "usr_abc",
        }
        if include_install_signature:
            config["install_signature"] = self._make_install_signature(
                state="", user_id="usr_abc", account_id="acct_123"
            )

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "stripe", "config": config},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        mock_instance.write_posthog_secrets.assert_called_once_with(self.team.pk, self.user)

    @patch("posthog.api.integration.StripeIntegration")
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_marketplace_callback_rejects_forged_install_signature_when_present(
        self, mock_oauth_response, MockStripeIntegration, stripe_settings, client: HttpClient
    ):
        forged = self._make_install_signature(state="", user_id="usr_abc", account_id="acct_123", secret="wrong_secret")
        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "stripe",
                "config": {
                    "code": "oauth_code_123",
                    "stripe_user_id": "acct_123",
                    "account_id": "acct_123",
                    "user_id": "usr_abc",
                    "install_signature": forged,
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "stripe_install_signature_invalid" in response.content.decode()
        mock_oauth_response.assert_not_called()
        MockStripeIntegration.assert_not_called()

    @patch("posthog.api.integration.StripeIntegration")
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_marketplace_callback_rejects_when_different_stripe_account_connected(
        self, mock_oauth_response, MockStripeIntegration, stripe_settings, client: HttpClient
    ):
        self._create_stripe_integration()

        sig = self._make_install_signature(state="", user_id="usr_xyz", account_id="acct_999")
        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "stripe",
                "config": {
                    "code": "oauth_code_999",
                    "stripe_user_id": "acct_999",
                    "account_id": "acct_999",
                    "user_id": "usr_xyz",
                    "install_signature": sig,
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "stripe_integration_conflict" in response.content.decode()
        mock_oauth_response.assert_not_called()
        MockStripeIntegration.assert_not_called()

    @patch("posthog.api.integration.StripeIntegration")
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_marketplace_callback_allows_reinstall_of_same_stripe_account(
        self, mock_oauth_response, MockStripeIntegration, stripe_settings, client: HttpClient
    ):
        existing = self._create_stripe_integration()
        mock_oauth_response.return_value = existing
        mock_instance = MagicMock()
        MockStripeIntegration.return_value = mock_instance

        sig = self._make_install_signature(state="", user_id="usr_abc", account_id="acct_123")
        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "stripe",
                "config": {
                    "code": "oauth_code_123",
                    "stripe_user_id": "acct_123",
                    "account_id": "acct_123",
                    "user_id": "usr_abc",
                    "install_signature": sig,
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        mock_oauth_response.assert_called_once()

    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_stripe_oauth_exchange_failure_returns_error(
        self, mock_oauth_response, stripe_settings, client: HttpClient
    ):
        mock_oauth_response.side_effect = Exception("Stripe returned invalid_grant")

        sig = self._make_install_signature(state="", user_id="usr_abc", account_id="acct_123")
        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "stripe",
                "config": {
                    "code": "ac_invalid",
                    "stripe_user_id": "acct_123",
                    "account_id": "acct_123",
                    "user_id": "usr_abc",
                    "install_signature": sig,
                },
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert not Integration.objects.filter(team_id=self.team.pk, kind="stripe").exists()


class TestOauthIntegrationRevokeOnDisconnect:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db, settings):
        settings.SALESFORCE_CONSUMER_KEY = "sf-key"
        settings.SALESFORCE_CONSUMER_SECRET = "sf-secret"
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    def _create_salesforce_integration(
        self,
        sensitive_config: dict | None = None,
        instance_url: str = "https://example.my.salesforce.com",
    ) -> Integration:
        return Integration.objects.create(
            team=self.team,
            kind="salesforce",
            config={"instance_url": instance_url},
            sensitive_config=(
                {"access_token": "sf-access", "refresh_token": "sf-refresh"}
                if sensitive_config is None
                else sensitive_config
            ),
            integration_id=instance_url,
            created_by=self.user,
        )

    @patch("posthog.models.integration.oauth.requests.post")
    def test_destroy_salesforce_revokes_token_at_provider(self, mock_post, client: HttpClient):
        integration = self._create_salesforce_integration()

        client.force_login(self.user)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=integration.id).exists()
        mock_post.assert_called_once_with(
            "https://example.my.salesforce.com/services/oauth2/revoke",
            data={"token": "sf-refresh"},
            timeout=10,
            allow_redirects=False,
        )

    @patch("posthog.models.integration.oauth.requests.post")
    def test_destroy_sandbox_salesforce_revokes_at_sandbox_host(self, mock_post, client: HttpClient):
        # Sandbox integrations are stored as kind "salesforce" with a sandbox instance_url; revoking
        # must hit that host, not login.salesforce.com, or the sandbox grant is never invalidated.
        integration = self._create_salesforce_integration(
            instance_url="https://example--sandbox.sandbox.my.salesforce.com"
        )

        client.force_login(self.user)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=integration.id).exists()
        mock_post.assert_called_once_with(
            "https://example--sandbox.sandbox.my.salesforce.com/services/oauth2/revoke",
            data={"token": "sf-refresh"},
            timeout=10,
            allow_redirects=False,
        )

    @patch("posthog.models.integration.oauth.requests.post")
    def test_destroy_still_deletes_when_revoke_fails(self, mock_post, client: HttpClient):
        client.force_login(self.user)

        raising = self._create_salesforce_integration()
        mock_post.side_effect = Exception("Salesforce is down")
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{raising.id}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=raising.id).exists()

        rejected = self._create_salesforce_integration()
        mock_post.side_effect = None
        rejecting_response = MagicMock(status_code=400)
        rejecting_response.raise_for_status.side_effect = requests.HTTPError(
            "400 Client Error", response=rejecting_response
        )
        mock_post.return_value = rejecting_response
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{rejected.id}/")
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=rejected.id).exists()

    @patch("posthog.models.integration.oauth.requests.post")
    def test_destroy_without_tokens_skips_revoke(self, mock_post, client: HttpClient):
        integration = self._create_salesforce_integration(sensitive_config={})

        client.force_login(self.user)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=integration.id).exists()
        mock_post.assert_not_called()

    @patch("posthog.models.integration.oauth.requests.post")
    def test_destroy_kind_without_revoke_url_skips_revoke(self, mock_post, client: HttpClient):
        integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            config={"authed_user": {"id": "U123"}},
            sensitive_config={"access_token": "xoxb-test"},
            created_by=self.user,
        )

        client.force_login(self.user)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=integration.id).exists()
        mock_post.assert_not_called()


def _stripe_app_ids(orchestrator: str, settings_mock: MagicMock) -> Callable[[str, object], str]:
    def resolve(key: str, _caller: object) -> str:
        return orchestrator if key == "STRIPE_POSTHOG_OAUTH_CLIENT_ID" else getattr(settings_mock, key)

    return resolve


class TestStripeIntegrationOAuthTokens:
    @pytest.fixture(autouse=True)
    def setup(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(self.organization, "test@posthog.com", "test")
        self.oauth_app = OAuthApplication.objects.create(
            name="PostHog for Stripe",
            client_id="stripe_oauth_client_id",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
        )

    def _create_integration_with_tokens(self) -> tuple[Integration, OAuthAccessToken, OAuthRefreshToken]:
        integration = Integration.objects.create(
            team=self.team,
            kind="stripe",
            config={"account_name": "Test (acct_123)"},
            sensitive_config={"access_token": "sk_live_test"},
            integration_id="acct_123",
            created_by=self.user,
        )
        access_token = OAuthAccessToken.objects.create(
            application=self.oauth_app,
            token="ph_access_token_test",
            user=self.user,
            expires=timezone.now() + timedelta(days=365),
            scope=StripeIntegration.SCOPES,
            scoped_teams=[self.team.pk],
        )
        refresh_token = OAuthRefreshToken.objects.create(
            application=self.oauth_app,
            token="ph_refresh_token_test",
            user=self.user,
            access_token=access_token,
            scoped_teams=[self.team.pk],
        )
        return integration, access_token, refresh_token

    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_destroy_oauth_tokens_deletes_tokens(
        self, mock_settings: MagicMock, mock_get_or_settings: MagicMock
    ) -> None:
        mock_get_or_settings.side_effect = _stripe_app_ids("orchestrator_client_id", mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = self.oauth_app.client_id
        integration, access_token, refresh_token = self._create_integration_with_tokens()
        unlinked_refresh_token = OAuthRefreshToken.objects.create(
            application=self.oauth_app,
            token="ph_refresh_unlinked",
            user=self.user,
            access_token=None,
            revoked=timezone.now(),
            scoped_teams=[self.team.pk],
        )
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        partner_key, own_key, other_team_partner_key = (
            mint_personal_api_key(
                self.user,
                label="Key",
                scopes=["query:read"],
                teams=AccessibleTeams.for_user(self.user, [team.pk]),
                organization_ids=[str(self.organization.id)],
                provisioned_by=provisioned_by,
            ).key
            for team, provisioned_by in [
                (self.team, self.oauth_app),
                (self.team, None),
                (other_team, self.oauth_app),
            ]
        )
        stripe_int = StripeIntegration(integration)

        stripe_int._destroy_posthog_oauth_tokens()

        assert not OAuthAccessToken.objects.filter(pk=access_token.pk).exists()
        assert not OAuthRefreshToken.objects.filter(pk=refresh_token.pk).exists()
        assert not OAuthRefreshToken.objects.filter(pk=unlinked_refresh_token.pk).exists()
        assert set(PersonalAPIKey.objects.values_list("id", flat=True)) == {own_key.id, other_team_partner_key.id}
        assert not PersonalAPIKey.objects.filter(pk=partner_key.pk).exists()

    @pytest.mark.parametrize("other_credential", ["other_team_only", "shared_with_this_team"])
    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_destroy_oauth_tokens_only_affects_same_team(
        self, mock_settings: MagicMock, mock_get_or_settings: MagicMock, other_credential: str
    ) -> None:
        mock_get_or_settings.side_effect = _stripe_app_ids("orchestrator_client_id", mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = self.oauth_app.client_id
        integration, _, _ = self._create_integration_with_tokens()

        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        other_scoped_teams = {
            "other_team_only": [other_team.pk],
            "shared_with_this_team": [self.team.pk, other_team.pk],
        }[other_credential]
        other_access_token = OAuthAccessToken.objects.create(
            application=self.oauth_app,
            token="ph_access_other",
            user=self.user,
            expires=timezone.now() + timedelta(days=365),
            scope=StripeIntegration.SCOPES,
            scoped_teams=other_scoped_teams,
        )
        other_refresh_token = OAuthRefreshToken.objects.create(
            application=self.oauth_app,
            token="ph_refresh_other",
            user=self.user,
            access_token=other_access_token,
            scoped_teams=other_scoped_teams,
        )

        stripe_int = StripeIntegration(integration)
        stripe_int._destroy_posthog_oauth_tokens()

        other_access_token.refresh_from_db()
        other_refresh_token.refresh_from_db()
        assert other_access_token.scoped_teams == [other_team.pk]
        assert other_refresh_token.scoped_teams == [other_team.pk]

    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_destroy_oauth_tokens_noop_when_no_oauth_app(
        self, mock_settings: MagicMock, mock_get_or_settings: MagicMock
    ) -> None:
        mock_get_or_settings.side_effect = _stripe_app_ids("", mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = None
        integration, access_token, refresh_token = self._create_integration_with_tokens()
        stripe_int = StripeIntegration(integration)

        stripe_int._destroy_posthog_oauth_tokens()

        assert OAuthAccessToken.objects.filter(pk=access_token.pk).exists()
        assert OAuthRefreshToken.objects.filter(pk=refresh_token.pk).exists()

    @pytest.mark.parametrize("marketplace_setting", ["configured", "unset", "equal_to_orchestrator"])
    @override_settings(STRIPE_APP_CLIENT_ID="stripe_app_client_id", STRIPE_APP_SECRET_KEY="sk_test")
    @patch("stripe.StripeClient")
    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_marketplace_token_never_mints_on_the_orchestrator_application(
        self,
        mock_settings: MagicMock,
        mock_get_or_settings: MagicMock,
        MockStripeClient: MagicMock,
        marketplace_setting: str,
    ) -> None:
        orchestrator_app = OAuthApplication.objects.create(
            name="Stripe orchestrator",
            client_id="orchestrator_client_id",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
        )
        mock_get_or_settings.side_effect = _stripe_app_ids(orchestrator_app.client_id, mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = {
            "configured": self.oauth_app.client_id,
            "unset": "",
            "equal_to_orchestrator": orchestrator_app.client_id,
        }[marketplace_setting]
        MockStripeClient.return_value = MagicMock()

        integration = Integration.objects.create(
            team=self.team,
            kind="stripe",
            config={},
            sensitive_config={},
            integration_id="acct_split",
            created_by=self.user,
        )
        publication = StripeIntegration(integration).write_posthog_secrets(self.team.pk, self.user)

        minted = OAuthAccessToken.objects.filter(scoped_teams__contains=[self.team.pk])
        assert not minted.filter(application=orchestrator_app).exists()

        if marketplace_setting == "configured":
            assert publication.unwritten == ()
            assert minted.latest("id").application == self.oauth_app
        else:
            assert publication.unwritten == STRIPE_POSTHOG_SECRET_NAMES
            assert not minted.exists()

    @patch("posthog.models.integration.stripe.lock_oauth_connection")
    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_destroy_oauth_tokens_spans_the_pre_split_application(
        self, mock_settings: MagicMock, mock_get_or_settings: MagicMock, mock_lock: MagicMock
    ) -> None:
        marketplace_app = OAuthApplication.objects.create(
            name="Stripe marketplace",
            client_id="marketplace_client_id",
            client_type=OAuthApplication.CLIENT_CONFIDENTIAL,
            authorization_grant_type=OAuthApplication.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://example.com/callback",
            algorithm="RS256",
        )
        mock_get_or_settings.side_effect = _stripe_app_ids(self.oauth_app.client_id, mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = marketplace_app.client_id

        integration, legacy_access, legacy_refresh = self._create_integration_with_tokens()

        def mint_while_waiting(**kwargs):
            OAuthAccessToken.objects.get_or_create(
                token="ph_access_minted_at_lock",
                defaults={
                    "application": self.oauth_app,
                    "user": self.user,
                    "expires": timezone.now() + timedelta(days=1),
                    "scope": StripeIntegration.SCOPES,
                    "scoped_teams": [self.team.pk],
                },
            )

        mock_lock.side_effect = mint_while_waiting

        StripeIntegration(integration)._destroy_posthog_oauth_tokens()

        assert not OAuthAccessToken.objects.filter(pk=legacy_access.pk).exists()
        assert not OAuthRefreshToken.objects.filter(pk=legacy_refresh.pk).exists()
        assert not OAuthAccessToken.objects.filter(token="ph_access_minted_at_lock").exists()
        locked_pairs = {(call.kwargs["user_id"], call.kwargs["application_id"]) for call in mock_lock.call_args_list}
        assert locked_pairs == {(self.user.pk, marketplace_app.id), (self.user.pk, self.oauth_app.id)}

    @override_settings(STRIPE_APP_CLIENT_ID="stripe_app_client_id", STRIPE_APP_SECRET_KEY="sk_test")
    @patch("stripe.StripeClient")
    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_write_posthog_secrets_uses_account_scope(
        self, mock_settings: MagicMock, mock_get_or_settings: MagicMock, MockStripeClient: MagicMock
    ) -> None:
        mock_get_or_settings.side_effect = _stripe_app_ids("orchestrator_client_id", mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = self.oauth_app.client_id
        mock_client = MagicMock()
        MockStripeClient.return_value = mock_client

        integration = Integration.objects.create(
            team=self.team,
            kind="stripe",
            config={},
            sensitive_config={},
            integration_id="acct_456",
            created_by=self.user,
        )
        stripe_int = StripeIntegration(integration)
        stripe_int.write_posthog_secrets(self.team.pk, self.user)

        calls = mock_client.apps.secrets.create.call_args_list
        assert len(calls) == 5
        for call in calls:
            assert call.kwargs["params"]["scope"] == {"type": "account"}
            assert call.kwargs["options"] == {"stripe_account": "acct_456"}

        secret_payloads = {call.kwargs["params"]["name"]: call.kwargs["params"]["payload"] for call in calls}
        assert secret_payloads["posthog_project_id"] == str(self.team.pk)
        assert secret_payloads["posthog_oauth_client_id"] == self.oauth_app.client_id

    @override_settings(STRIPE_APP_CLIENT_ID="stripe_app_client_id", STRIPE_APP_SECRET_KEY="sk_test")
    @patch("stripe.StripeClient")
    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_write_posthog_secrets_mints_read_only_token(
        self, mock_settings: MagicMock, mock_get_or_settings: MagicMock, MockStripeClient: MagicMock
    ) -> None:
        mock_get_or_settings.side_effect = _stripe_app_ids("orchestrator_client_id", mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = self.oauth_app.client_id
        MockStripeClient.return_value = MagicMock()

        integration = Integration.objects.create(
            team=self.team,
            kind="stripe",
            config={},
            sensitive_config={},
            integration_id="acct_scope",
            created_by=self.user,
        )
        StripeIntegration(integration).write_posthog_secrets(self.team.pk, self.user)

        token = OAuthAccessToken.objects.filter(application=self.oauth_app).latest("id")

        assert set(token.scope.split()) == {
            "customer_journey:read",
            "experiment:read",
            "feature_flag:read",
            "insight:read",
            "query:read",
        }
        assert not [scope for scope in token.scope.split() if scope.endswith(":write")]
        assert token.scoped_teams == [self.team.pk]
        assert OAuthRefreshToken.objects.get(access_token=token).scoped_teams == [self.team.pk]

    @override_settings(STRIPE_APP_CLIENT_ID="stripe_app_client_id", STRIPE_APP_SECRET_KEY="sk_test")
    @patch("stripe.StripeClient")
    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_clear_posthog_secrets_uses_account_scope(
        self, mock_settings: MagicMock, mock_get_or_settings: MagicMock, MockStripeClient: MagicMock
    ) -> None:
        mock_get_or_settings.side_effect = _stripe_app_ids("", mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = None
        mock_client = MagicMock()
        MockStripeClient.return_value = mock_client

        integration = Integration.objects.create(
            team=self.team,
            kind="stripe",
            config={},
            sensitive_config={},
            integration_id="acct_789",
            created_by=self.user,
        )
        stripe_int = StripeIntegration(integration)
        stripe_int.clear_posthog_secrets()

        calls = mock_client.apps.secrets.delete_where.call_args_list
        assert len(calls) == 5
        for call in calls:
            assert call.kwargs["params"]["scope"] == {"type": "account"}
            assert call.kwargs["options"] == {"stripe_account": "acct_789"}

    @parameterized.expand(
        [
            ("write", "write_posthog_secrets"),
            ("clear", "clear_posthog_secrets"),
        ]
    )
    @override_settings(STRIPE_APP_CLIENT_ID="stripe_app_client_id", STRIPE_APP_SECRET_KEY="sk_live")
    @patch("stripe.StripeClient")
    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_stripe_client_uses_live_secret(
        self,
        _name: str,
        method_name: str,
        mock_settings: MagicMock,
        mock_get_or_settings: MagicMock,
        MockStripeClient: MagicMock,
    ) -> None:
        mock_get_or_settings.side_effect = _stripe_app_ids("orchestrator_client_id", mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = self.oauth_app.client_id
        MockStripeClient.return_value = MagicMock()

        integration = Integration.objects.create(
            team=self.team,
            kind="stripe",
            config={},
            sensitive_config={},
            integration_id=f"acct_{_name}",
            created_by=self.user,
        )
        stripe_int = StripeIntegration(integration)
        if method_name == "write_posthog_secrets":
            stripe_int.write_posthog_secrets(self.team.pk, self.user)
        else:
            stripe_int.clear_posthog_secrets()

        MockStripeClient.assert_called_once_with("sk_live")

    @override_settings(STRIPE_APP_CLIENT_ID="", STRIPE_APP_SECRET_KEY="")
    @patch("posthog.models.integration.stripe.capture_exception")
    @patch("stripe.StripeClient")
    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_write_posthog_secrets_skips_when_keys_missing(
        self,
        mock_settings: MagicMock,
        mock_get_or_settings: MagicMock,
        MockStripeClient: MagicMock,
        mock_capture: MagicMock,
    ) -> None:
        mock_get_or_settings.side_effect = _stripe_app_ids("orchestrator_client_id", mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = self.oauth_app.client_id
        MockStripeClient.return_value = MagicMock()

        integration = Integration.objects.create(
            team=self.team,
            kind="stripe",
            config={},
            sensitive_config={},
            integration_id="acct_missing_write",
            created_by=self.user,
        )
        stripe_int = StripeIntegration(integration)
        stripe_int.write_posthog_secrets(self.team.pk, self.user)

        MockStripeClient.assert_not_called()
        mock_capture.assert_called_once()
        assert not OAuthAccessToken.objects.filter(scoped_teams__contains=[self.team.pk]).exists()
        captured_exc = mock_capture.call_args.args[0]
        assert isinstance(captured_exc, NotImplementedError)

    @pytest.mark.parametrize(
        "failing_secrets,credential_kept",
        [
            (STRIPE_POSTHOG_SECRET_NAMES, False),
            (("posthog_refresh_token",), True),
        ],
        ids=["every_write_fails", "refresh_token_write_fails"],
    )
    @override_settings(STRIPE_APP_CLIENT_ID="stripe_app_client_id", STRIPE_APP_SECRET_KEY="sk_test")
    @patch("stripe.StripeClient")
    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_write_posthog_secrets_keeps_the_credential_only_when_a_secret_reaches_stripe(
        self,
        mock_settings: MagicMock,
        mock_get_or_settings: MagicMock,
        MockStripeClient: MagicMock,
        failing_secrets: tuple[str, ...],
        credential_kept: bool,
    ) -> None:
        mock_get_or_settings.side_effect = _stripe_app_ids("orchestrator_client_id", mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = self.oauth_app.client_id

        def create_secret(params, options):
            if params["name"] in failing_secrets:
                raise Exception("simulated Stripe API failure")

        MockStripeClient.return_value.apps.secrets.create.side_effect = create_secret

        integration = Integration.objects.create(
            team=self.team,
            kind="stripe",
            config={},
            sensitive_config={},
            integration_id="acct_write_failure",
            created_by=self.user,
        )
        publication = StripeIntegration(integration).write_posthog_secrets(self.team.pk, self.user)

        assert publication.unwritten == failing_secrets
        assert OAuthAccessToken.objects.filter(scoped_teams__contains=[self.team.pk]).exists() is credential_kept
        assert OAuthRefreshToken.objects.filter(scoped_teams__contains=[self.team.pk]).exists() is credential_kept

    @override_settings(STRIPE_APP_CLIENT_ID="", STRIPE_APP_SECRET_KEY="")
    @patch("posthog.models.integration.stripe.capture_exception")
    @patch("stripe.StripeClient")
    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_clear_posthog_secrets_skips_and_revokes_tokens_when_keys_missing(
        self,
        mock_settings: MagicMock,
        mock_get_or_settings: MagicMock,
        MockStripeClient: MagicMock,
        mock_capture: MagicMock,
    ) -> None:
        mock_get_or_settings.side_effect = _stripe_app_ids("orchestrator_client_id", mock_settings)
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = self.oauth_app.client_id
        MockStripeClient.return_value = MagicMock()

        integration, access_token, refresh_token = self._create_integration_with_tokens()

        stripe_int = StripeIntegration(integration)
        stripe_int.clear_posthog_secrets()

        MockStripeClient.assert_not_called()
        mock_capture.assert_called_once()
        assert not OAuthAccessToken.objects.filter(pk=access_token.pk).exists()
        assert not OAuthRefreshToken.objects.filter(pk=refresh_token.pk).exists()

    @parameterized.expand(
        [
            ("unreachable", CredentialsServiceUnreachableError("credentials service down")),
            ("in_recovery", SecretInRecoveryError("STRIPE_APP_SECRET_KEY")),
        ]
    )
    @patch("stripe.StripeClient")
    @patch("posthog.models.integration.stripe.get_or_settings")
    @patch("posthog.models.integration.stripe.settings")
    def test_clear_posthog_secrets_revokes_tokens_when_credential_lookup_raises(
        self,
        _name: str,
        error: CredentialsServiceFailure,
        mock_settings: MagicMock,
        mock_get_or_settings: MagicMock,
        MockStripeClient: MagicMock,
    ) -> None:
        mock_get_or_settings.side_effect = error
        mock_settings.STRIPE_MARKETPLACE_OAUTH_CLIENT_ID = self.oauth_app.client_id
        mock_settings.STRIPE_POSTHOG_OAUTH_CLIENT_ID = "orchestrator_client_id"

        integration, access_token, refresh_token = self._create_integration_with_tokens()

        with patch("posthog.models.integration.oauth.OauthIntegration.client_credentials_for_kind", side_effect=error):
            with pytest.raises(type(error)):
                StripeIntegration(integration).clear_posthog_secrets()

        MockStripeClient.assert_not_called()
        assert not OAuthAccessToken.objects.filter(pk=access_token.pk).exists()
        assert not OAuthRefreshToken.objects.filter(pk=refresh_token.pk).exists()


def _make_github_branches_response(names: list[str], has_next: bool = False) -> MagicMock:
    """Build a mock requests.Response for the GitHub branches API."""
    response = MagicMock()
    response.status_code = 200
    response.json.return_value = [{"name": n} for n in names]
    link = '<https://api.github.com/next>; rel="next"' if has_next else ""
    response.headers = {"Link": link}
    return response


class TestGitHubBranches:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )
        self.integration = Integration.objects.create(
            team=self.team,
            kind="github",
            config={"installation_id": "12345", "refreshed_at": 0, "expires_in": 999999},
            sensitive_config={"access_token": "test-token"},
        )
        self.github = GitHubIntegration(self.integration, source="test", priority=Priority.CRITICAL)

    @patch("posthog.egress.transport.transport.requests.request")
    def test_list_branches_returns_first_page(self, mock_request):
        names = [f"branch-{i}" for i in range(100)]
        mock_request.return_value = _make_github_branches_response(names, has_next=True)

        branches, has_more = self.github.list_branches("org/repo", limit=100, offset=0)

        assert branches == names
        assert has_more is True
        mock_request.assert_called_once()
        assert "page=1" in mock_request.call_args[0][1]

    @patch("posthog.egress.transport.transport.requests.request")
    def test_list_branches_offset_skips_pages(self, mock_request):
        """Requesting offset=200 should start fetching from GitHub page 3."""
        page3_names = [f"branch-{i}" for i in range(200, 300)]
        mock_request.return_value = _make_github_branches_response(page3_names, has_next=True)

        branches, has_more = self.github.list_branches("org/repo", limit=100, offset=200)

        assert branches == page3_names
        assert has_more is True
        assert mock_request.call_count == 1
        assert "page=3" in mock_request.call_args[0][1]

    @patch("posthog.egress.transport.transport.requests.request")
    def test_list_branches_last_page_no_more(self, mock_request):
        names = [f"branch-{i}" for i in range(50)]
        mock_request.return_value = _make_github_branches_response(names, has_next=False)

        branches, has_more = self.github.list_branches("org/repo", limit=100, offset=0)

        assert branches == names
        assert has_more is False

    @patch("posthog.egress.transport.transport.requests.request")
    def test_list_branches_spans_two_github_pages(self, mock_request):
        """An offset that doesn't align with per_page=100 requires fetching two GitHub pages."""
        page1_names = [f"branch-{i}" for i in range(100)]
        page2_names = [f"branch-{i}" for i in range(100, 200)]

        mock_request.side_effect = [
            _make_github_branches_response(page1_names, has_next=True),
            _make_github_branches_response(page2_names, has_next=False),
        ]

        branches, has_more = self.github.list_branches("org/repo", limit=100, offset=50)

        assert len(branches) == 100
        assert branches == [f"branch-{i}" for i in range(50, 150)]
        # There are still branches 150-199 beyond this window
        assert has_more is True
        assert mock_request.call_count == 2

    @patch("posthog.egress.transport.transport.requests.request")
    def test_list_branches_empty_repo(self, mock_request):
        mock_request.return_value = _make_github_branches_response([], has_next=False)

        branches, has_more = self.github.list_branches("org/repo")

        assert branches == []
        assert has_more is False

    @patch("posthog.egress.transport.transport.requests.request")
    def test_list_branches_401_triggers_refresh_and_retry(self, mock_request):
        unauthorized = MagicMock()
        unauthorized.status_code = 401

        names = ["main", "develop"]
        success = _make_github_branches_response(names, has_next=False)

        mock_request.side_effect = [unauthorized, success]

        with patch.object(self.github, "refresh_access_token"):
            branches, has_more = self.github.list_branches("org/repo")

        assert branches == names
        assert mock_request.call_count == 2

    @patch("posthog.models.integration.github.GitHubIntegration.list_cached_branches")
    def test_api_endpoint_passes_search_limit_offset(self, mock_list_cached, client: HttpClient):
        mock_list_cached.return_value = ([f"branch-{i}" for i in range(10)], "main", True)
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.integration.pk}/github_branches/",
            {"repo": "org/repo", "search": "feature", "limit": "10", "offset": "50"},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["branches"]) == 10
        assert data["has_more"] is True
        assert parse_qs(urlparse(data["next"]).query)["offset"] == ["60"]
        assert parse_qs(urlparse(data["previous"]).query)["offset"] == ["40"]
        assert data["default_branch"] == "main"
        mock_list_cached.assert_called_once_with(
            "org/repo",
            search="feature",
            limit=10,
            offset=50,
        )

    @patch("posthog.models.integration.github.GitHubIntegration.list_cached_branches")
    def test_api_endpoint_default_branch_first_on_page_one(self, mock_list_cached, client: HttpClient):
        mock_list_cached.return_value = (["main", "alpha", "zebra"], "main", False)
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.integration.pk}/github_branches/",
            {"repo": "org/repo"},
        )

        data = response.json()
        assert data["branches"][0] == "main"
        assert data["default_branch"] == "main"

    @patch("posthog.models.integration.github.GitHubIntegration.list_cached_branches")
    def test_api_endpoint_pages_cached_branches_without_reinserting_default(self, mock_list_cached, client: HttpClient):
        mock_list_cached.return_value = (["other"], "main", False)
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.integration.pk}/github_branches/",
            {"repo": "org/repo", "offset": "100"},
        )

        data = response.json()
        assert data["branches"] == ["other"]

    @patch("posthog.models.integration.github.GitHubIntegration.list_cached_branches")
    def test_api_endpoint_prepends_default_branch_even_when_not_in_list(self, mock_list_cached, client: HttpClient):
        mock_list_cached.return_value = (["main", "alpha", "beta"], "main", False)
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.integration.pk}/github_branches/",
            {"repo": "org/repo"},
        )

        data = response.json()
        assert data["branches"] == ["main", "alpha", "beta"]

    @patch("posthog.models.integration.github.GitHubIntegration.get_default_branch", return_value="main")
    @patch("posthog.models.integration.github.GitHubIntegration.list_branches")
    def test_api_endpoint_validates_limit_max(self, mock_list, mock_default, client: HttpClient):
        mock_list.return_value = ([], False)
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{self.integration.pk}/github_branches/",
            {"repo": "org/repo", "limit": "1001"},
        )

        assert response.status_code == 400

    @patch("posthog.egress.transport.transport.requests.request")
    def test_get_default_branch_is_cached(self, mock_request):
        from django.core.cache import cache

        cache.clear()

        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"default_branch": "develop"}
        mock_request.return_value = response

        first = self.github.get_default_branch("org/repo-cache-test")
        second = self.github.get_default_branch("org/repo-cache-test")

        assert first == "develop"
        assert second == "develop"
        assert mock_request.call_count == 1


class TestAnthropicIntegration:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    @staticmethod
    def _mock_anthropic_validate_key(mock_anthropic_class) -> MagicMock:
        """Configure the patched `Anthropic` class so `validate_key()` (now hits `/v1/agents`) succeeds."""
        mock_client = MagicMock()
        mock_anthropic_class.return_value = mock_client
        mock_client.get.return_value = {"data": []}
        return mock_client

    @patch("anthropic.Anthropic")
    def test_create_with_valid_key(self, mock_anthropic_class, client: HttpClient):
        self._mock_anthropic_validate_key(mock_anthropic_class)

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "anthropic",
                "config": {"api_key": "sk-ant-test", "workspace_label": "production"},
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["kind"] == "anthropic"

        integration = Integration.objects.get(id=response.json()["id"])
        assert integration.kind == "anthropic"
        assert integration.team == self.team
        assert integration.config == {"workspace_label": "production"}
        assert integration.sensitive_config == {"api_key": "sk-ant-test"}
        assert integration.integration_id == "production"
        assert integration.created_by == self.user

        # Assert the anthropic-beta was called to validate the key during creation.
        get_call = mock_anthropic_class.return_value.get.call_args
        assert get_call.args[0] == "/v1/agents"
        assert get_call.kwargs["options"]["headers"]["anthropic-beta"] == "managed-agents-2026-04-01"

    @patch("anthropic.Anthropic")
    def test_create_strips_whitespace_from_api_key(self, mock_anthropic_class, client: HttpClient):
        self._mock_anthropic_validate_key(mock_anthropic_class)

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "anthropic", "config": {"api_key": "  sk-ant-test  "}},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        integration = Integration.objects.get(id=response.json()["id"])
        assert integration.sensitive_config == {"api_key": "sk-ant-test"}

    @patch("anthropic.Anthropic")
    def test_create_without_workspace_label_uses_default_id(self, mock_anthropic_class, client: HttpClient):
        self._mock_anthropic_validate_key(mock_anthropic_class)

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "anthropic", "config": {"api_key": "sk-ant-test"}},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        integration = Integration.objects.get(id=response.json()["id"])
        assert integration.config == {}
        assert integration.integration_id == f"workspace-{self.team.pk}"

    @patch("anthropic.Anthropic")
    def test_create_rejects_existing_workspace_without_force(self, mock_anthropic_class, client: HttpClient):
        self._mock_anthropic_validate_key(mock_anthropic_class)

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "anthropic", "config": {"api_key": "sk-ant-first", "workspace_label": "production"}},
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_201_CREATED
        first_id = response.json()["id"]

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "anthropic", "config": {"api_key": "sk-ant-second", "workspace_label": "production"}},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "already exists" in str(response.json())
        # Original key untouched.
        integration = Integration.objects.get(id=first_id)
        assert integration.sensitive_config == {"api_key": "sk-ant-first"}

    @patch("anthropic.Anthropic")
    def test_create_overwrites_with_force_flag(self, mock_anthropic_class, client: HttpClient):
        self._mock_anthropic_validate_key(mock_anthropic_class)

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "anthropic", "config": {"api_key": "sk-ant-first", "workspace_label": "production"}},
            content_type="application/json",
        )
        first_id = response.json()["id"]

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "anthropic",
                "config": {"api_key": "sk-ant-second", "workspace_label": "production", "force": True},
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        # Same row reused (same (team, kind, integration_id) tuple) with rotated key.
        assert response.json()["id"] == first_id
        integration = Integration.objects.get(id=first_id)
        assert integration.sensitive_config == {"api_key": "sk-ant-second"}

    @pytest.mark.parametrize(
        "config,expected_error_substring",
        [
            ({}, "Anthropic API key"),
            ({"api_key": ""}, "Anthropic API key"),
            ({"api_key": "   "}, "Anthropic API key"),
            ({"api_key": "sk-ant-with\nnewline"}, "must not contain whitespace"),
            ({"api_key": "sk-ant-test", "workspace_label": "x" * 200}, "characters or fewer"),
            ({"api_key": "sk-ant-test", "workspace_label": "workspace-foo"}, "cannot start with"),
            ({"api_key": "sk-ant-test", "workspace_label": 42}, "Workspace label must be a string"),
        ],
    )
    @patch("anthropic.Anthropic")
    def test_create_rejects_invalid_payload(
        self,
        mock_anthropic_class,
        config: dict,
        expected_error_substring: str,
        client: HttpClient,
    ):
        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "anthropic", "config": config},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert expected_error_substring in str(response.json())
        assert not Integration.objects.filter(kind="anthropic", team=self.team).exists()
        # Validation never reached the SDK boundary.
        mock_anthropic_class.assert_not_called()

    @pytest.mark.parametrize(
        "error_class_name,expected_error_substring",
        [
            ("AuthenticationError", "Invalid Anthropic API key"),
            ("PermissionDeniedError", "missing required permissions"),
            ("APIConnectionError", "Could not reach Anthropic"),
        ],
    )
    @patch("anthropic.Anthropic")
    def test_create_rejects_anthropic_failures(
        self,
        mock_anthropic_class,
        error_class_name: str,
        expected_error_substring: str,
        client: HttpClient,
    ):
        import anthropic

        error_class = getattr(anthropic, error_class_name)
        mock_client = MagicMock()
        mock_anthropic_class.return_value = mock_client
        if error_class_name == "APIConnectionError":
            mock_client.get.side_effect = error_class(request=MagicMock())
        else:
            mock_client.get.side_effect = error_class(
                message="upstream error",
                response=MagicMock(),
                body=None,
            )

        client.force_login(self.user)
        response = client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {"kind": "anthropic", "config": {"api_key": "sk-ant-bad"}},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert expected_error_substring in str(response.json())
        assert not Integration.objects.filter(kind="anthropic", team=self.team).exists()

    def _make_integration(self, *, integration_id: str = "production") -> Integration:
        return Integration.objects.create(
            team=self.team,
            kind="anthropic",
            integration_id=integration_id,
            config={"workspace_label": integration_id},
            sensitive_config={"api_key": "sk-ant-test"},
            created_by=self.user,
        )

    @patch("anthropic.Anthropic")
    def test_anthropic_managed_agents_action(self, mock_anthropic_class, client: HttpClient):
        from django.core.cache import cache

        cache.clear()
        mock_client = MagicMock()
        mock_anthropic_class.return_value = mock_client
        mock_client.get.return_value = {
            "data": [
                {"id": "agt_1", "name": "Support bot", "version": "v3"},
                {"id": "agt_2", "name": "Sales bot", "version": "v1"},
            ],
            "next_cursor": None,
        }
        integration = self._make_integration()
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{integration.id}/anthropic_managed_agents/"
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["agents"] == [
            {"id": "agt_1", "name": "Support bot", "version": "v3"},
            {"id": "agt_2", "name": "Sales bot", "version": "v1"},
        ]
        assert body["has_more"] is False
        assert body["next_cursor"] is None
        path_arg = mock_client.get.call_args.args[0]
        headers = mock_client.get.call_args.kwargs["options"]["headers"]
        assert path_arg == "/v1/agents"
        assert headers["anthropic-beta"] == "managed-agents-2026-04-01"

    @patch("anthropic.Anthropic")
    def test_anthropic_managed_agents_action_caches_default_page(self, mock_anthropic_class, client: HttpClient):
        from django.core.cache import cache

        cache.clear()
        mock_client = MagicMock()
        mock_anthropic_class.return_value = mock_client
        mock_client.get.return_value = {"data": [{"id": "agt_1", "name": "Bot"}], "next_cursor": None}
        integration = self._make_integration()
        client.force_login(self.user)

        url = f"/api/environments/{self.team.pk}/integrations/{integration.id}/anthropic_managed_agents/"
        first = client.get(url)
        second = client.get(url)

        assert first.status_code == status.HTTP_200_OK
        assert second.status_code == status.HTTP_200_OK
        # Second hit served from cache → SDK called only once.
        assert mock_client.get.call_count == 1

    @patch("anthropic.Anthropic")
    def test_anthropic_managed_agents_action_translates_auth_error(self, mock_anthropic_class, client: HttpClient):
        from django.core.cache import cache

        from anthropic import AuthenticationError

        cache.clear()
        mock_client = MagicMock()
        mock_anthropic_class.return_value = mock_client
        mock_client.get.side_effect = AuthenticationError(message="bad key", response=MagicMock(), body=None)
        integration = self._make_integration()
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{integration.id}/anthropic_managed_agents/"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "no longer valid" in str(response.json())
        # Failure is recorded on the integration so the UI can surface "needs reconnect".
        integration.refresh_from_db()
        assert integration.errors == ERROR_TOKEN_REFRESH_FAILED

    @patch("anthropic.Anthropic")
    def test_anthropic_managed_agents_action_rejects_wrong_kind(self, mock_anthropic_class, client: HttpClient):
        slack_integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T123",
            config={"team": {"id": "T123"}},
            sensitive_config={},
            created_by=self.user,
        )
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{slack_integration.id}/anthropic_managed_agents/"
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "is not an Anthropic integration" in str(response.json())
        mock_anthropic_class.assert_not_called()

    @patch("anthropic.Anthropic")
    def test_anthropic_managed_agent_environments_action(self, mock_anthropic_class, client: HttpClient):
        from django.core.cache import cache

        cache.clear()
        mock_client = MagicMock()
        mock_anthropic_class.return_value = mock_client
        mock_client.get.return_value = {"data": [{"id": "env_prod", "name": "Production"}], "next_cursor": "abc"}
        integration = self._make_integration()
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{integration.id}/anthropic_managed_agent_environments/"
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["environments"] == [{"id": "env_prod", "name": "Production"}]
        assert body["next_cursor"] == "abc"
        assert body["has_more"] is True

    @patch("anthropic.Anthropic")
    def test_anthropic_managed_agent_vaults_action(self, mock_anthropic_class, client: HttpClient):
        from django.core.cache import cache

        cache.clear()
        mock_client = MagicMock()
        mock_anthropic_class.return_value = mock_client
        mock_client.get.return_value = {"data": [{"id": "vault_1", "display_name": "Customer secrets"}]}
        integration = self._make_integration()
        client.force_login(self.user)

        response = client.get(
            f"/api/environments/{self.team.pk}/integrations/{integration.id}/anthropic_managed_agent_vaults/"
        )

        assert response.status_code == status.HTTP_200_OK
        body = response.json()
        assert body["vaults"] == [{"id": "vault_1", "display_name": "Customer secrets"}]
        assert body["has_more"] is False


class TestAliasedOauthCallbackKind:
    @pytest.fixture(autouse=True)
    def setup_environment(self, db, settings):
        settings.SALESFORCE_CONSUMER_KEY = "salesforce-client-id"
        settings.SALESFORCE_CONSUMER_SECRET = "salesforce-client-secret"
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )
        self.instance_url = "https://acme.my.salesforce.com"
        self.salesforce = Integration.objects.create(
            team=self.team,
            kind="salesforce",
            integration_id=self.instance_url,
            config={"instance_url": self.instance_url},
            sensitive_config={"access_token": "CRM_TOKEN", "refresh_token": "CRM_REFRESH"},
        )

    @pytest.mark.parametrize(
        "state_kind,expected_kind,expected_salesforce_token",
        [
            # pardot borrows the Salesforce app, so its state may rename the callback.
            ("pardot", "pardot", "CRM_TOKEN"),
            # hubspot borrows nothing, so the path wins and this stays a Salesforce reconnect.
            ("hubspot", "salesforce", "NEW_TOKEN"),
        ],
    )
    @patch("posthog.models.integration.oauth.requests.post")
    def test_state_kind_is_promoted_only_when_the_alias_table_allows_it(
        self, mock_post, state_kind, expected_kind, expected_salesforce_token, client: HttpClient
    ):
        # A client built before the Pardot callback moved posts "salesforce" while it carries a
        # Pardot grant. Both kinds key on the same instance URL, so that grant would land on the
        # team's Salesforce row.
        mock_post.return_value = MagicMock(status_code=200)
        mock_post.return_value.json.return_value = {
            "access_token": "NEW_TOKEN",
            "refresh_token": "NEW_REFRESH",
            "instance_url": self.instance_url,
        }
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {
                "kind": "salesforce",
                "config": {"state": f"token=csrf-tok&kind={state_kind}", "code": "oauth-code"},
            },
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["kind"] == expected_kind
        self.salesforce.refresh_from_db()
        assert self.salesforce.sensitive_config["access_token"] == expected_salesforce_token


class TestSlackPostHogCodeKindDeprecated:
    @pytest.fixture(autouse=True)
    def setup_environment(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    def test_create_slack_posthog_code_integration_rejected(self, client: HttpClient):
        client.force_login(self.user)

        response = client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": "slack-posthog-code", "config": {}},
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "deprecated" in json.dumps(response.json()).lower()
        assert not Integration.objects.filter(team=self.team, kind="slack-posthog-code").exists()

    def test_validate_kind_rejects_slack_posthog_code(self):
        serializer = IntegrationSerializer(data={"kind": "slack-posthog-code", "config": {}})

        assert not serializer.is_valid()
        assert "kind" in serializer.errors
        assert "deprecated" in str(serializer.errors["kind"]).lower()

    def test_validate_kind_accepts_other_kinds(self):
        # Sanity check — the validator must not reject unrelated kinds.
        serializer = IntegrationSerializer(data={"kind": "slack", "config": {}})

        serializer.is_valid()
        assert "kind" not in serializer.errors

    def test_validate_kind_rejects_whitespace_padded_kind(self):
        # PersonalConnectionRecentAuthPermission compares the raw kind, so a trimmed kind would bypass it.
        serializer = IntegrationSerializer(data={"kind": "posthog ", "config": {}})

        assert not serializer.is_valid()
        assert "kind" in serializer.errors


class TestIntegrationSerializerConfigValidation(SimpleTestCase):
    @parameterized.expand(
        [
            ("list", []),
            ("string", "not-an-object"),
            ("number", 123),
        ]
    )
    def test_rejects_non_object_config(self, _name: str, invalid_config: Any) -> None:
        serializer = IntegrationSerializer(data={"kind": "slack", "config": invalid_config})

        assert not serializer.is_valid()
        assert "config" in serializer.errors


class TestOauthIntegrationCreateConfigValidation(APIBaseTest):
    @parameterized.expand(
        [
            ("slack_missing_config", {"kind": "slack"}, "Config must be provided."),
            ("slack_empty_config", {"kind": "slack", "config": {}}, "Config must be provided."),
            (
                "slack_missing_code",
                {"kind": "slack", "config": {"state": "state"}},
                "OAuth authorization code must be provided.",
            ),
            ("stripe_missing_config", {"kind": "stripe"}, "Config must be provided."),
            ("stripe_empty_config", {"kind": "stripe", "config": {}}, "Config must be provided."),
            (
                "stripe_missing_code",
                {"kind": "stripe", "config": {"stripe_user_id": "acct_123"}},
                "OAuth authorization code must be provided.",
            ),
            ("salesforce_missing_config", {"kind": "salesforce"}, "Config must be provided."),
            ("slack_non_object_config", {"kind": "slack", "config": ["bad"]}, "Config must be a JSON object."),
        ]
    )
    def test_create_oauth_integration_rejects_invalid_config(
        self, _name: str, payload: dict[str, Any], expected_detail: str
    ) -> None:
        response = self.client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            payload,
            content_type="application/json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["attr"] == "config"
        assert expected_detail in response.json()["detail"]
        assert not Integration.objects.filter(team=self.team, kind=payload["kind"]).exists()


class TestLinearWebhookReconnectField:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    @pytest.mark.parametrize(
        "created_at,config,webhook_secret,expected",
        [
            pytest.param("2026-01-01T00:00:00Z", {}, "secret", True, id="connected_before_webhooks"),
            pytest.param("2026-11-01T00:00:00Z", {}, "secret", False, id="connected_after_webhooks"),
            pytest.param(
                "2026-01-01T00:00:00Z",
                {"authorized_at": int(datetime(2026, 11, 1, tzinfo=UTC).timestamp())},
                "secret",
                False,
                id="reconnected_after_webhooks",
            ),
            pytest.param(
                "2026-01-01T00:00:00Z",
                {"authorized_at": int(datetime(2026, 2, 1, tzinfo=UTC).timestamp())},
                "secret",
                True,
                id="reconnected_before_webhooks",
            ),
            pytest.param("2026-01-01T00:00:00Z", {}, "", None, id="instance_without_the_linear_app_webhook"),
        ],
    )
    def test_needs_webhook_reconnect(
        self, created_at: str, config: dict, webhook_secret: str, expected: bool | None, client: HttpClient
    ):
        with time_machine.travel(created_at, tick=False):
            integration = Integration.objects.create(
                team=self.team, kind="linear", integration_id="linear-org-1", config=config, sensitive_config={}
            )

        client.force_login(self.user)
        with override_settings(LINEAR_APP_WEBHOOK_SECRET=webhook_secret):
            response = client.get(f"/api/environments/{self.team.pk}/integrations/?kind=linear")

        assert response.status_code == status.HTTP_200_OK
        row = next(row for row in response.json()["results"] if row["id"] == integration.id)
        assert row["needs_webhook_reconnect"] is expected


class TestGitHubIntegrationListStatusFields:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    def _create_github_integration(self, team: Team, installation_id: str = "12345", **config) -> Integration:
        return Integration.objects.create(
            team=team,
            kind="github",
            config={
                "installation_id": installation_id,
                "account": {"name": "PostHog", "type": "Organization"},
                **config,
            },
            sensitive_config={"access_token": "ghs_token"},
            integration_id=installation_id,
            created_by=self.user,
        )

    def _list_github_row(self, client: HttpClient, integration_id: int) -> dict:
        client.force_login(self.user)
        response = client.get(f"/api/environments/{self.team.pk}/integrations/?kind=github")
        assert response.status_code == status.HTTP_200_OK
        return next(row for row in response.json()["results"] if row["id"] == integration_id)

    def test_installation_shared_false_when_this_is_the_only_team_row(self, client: HttpClient):
        integration = self._create_github_integration(self.team)
        # A personal row alone doesn't keep the App installed: destroy deletes it along with the team row.
        UserIntegration.objects.create(
            user=self.user, kind="github", integration_id="12345", config={}, sensitive_config={}
        )

        row = self._list_github_row(client, integration.id)

        assert row["installation_shared"] is False
        assert row["installation_status"] == "connected"

    def test_installation_shared_true_when_another_team_uses_the_installation(self, client: HttpClient):
        integration = self._create_github_integration(self.team)
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        self._create_github_integration(other_team)

        row = self._list_github_row(client, integration.id)

        assert row["installation_shared"] is True

    def test_listing_more_github_rows_does_not_add_queries(self, client: HttpClient):
        self._create_github_integration(self.team, installation_id="1")
        client.force_login(self.user)
        url = f"/api/environments/{self.team.pk}/integrations/?kind=github"

        def integration_table_queries() -> int:
            with CaptureQueriesContext(connection) as captured:
                assert client.get(url).status_code == status.HTTP_200_OK
            return sum(1 for query in captured.captured_queries if "posthog_integration" in query["sql"])

        integration_table_queries()  # warm the caches shared across requests
        with_one_row = integration_table_queries()
        for installation_id in ("2", "3", "4", "5"):
            self._create_github_integration(self.team, installation_id=installation_id)

        assert integration_table_queries() == with_one_row

    def test_installation_status_reports_unavailable_marker(self, client: HttpClient):
        integration = self._create_github_integration(self.team, installation_unavailable_since=1704110400)

        row = self._list_github_row(client, integration.id)

        assert row["installation_status"] == "unavailable"

    def test_status_fields_are_null_for_other_kinds(self, client: HttpClient):
        integration = Integration.objects.create(
            team=self.team, kind="databricks", integration_id="workspace-1", config={}, sensitive_config={}
        )

        client.force_login(self.user)
        response = client.get(f"/api/environments/{self.team.pk}/integrations/?kind=databricks")

        assert response.status_code == status.HTTP_200_OK
        row = next(row for row in response.json()["results"] if row["id"] == integration.id)
        assert row["installation_shared"] is None
        assert row["installation_status"] is None
        assert row["needs_webhook_reconnect"] is None

    @patch("posthog.models.github_integration_base.GitHubIntegrationBase.client_request")
    def test_list_heals_a_placeholder_account_name(self, mock_client_request, client: HttpClient):
        mock_client_request.return_value = MagicMock(
            status_code=200, json=lambda: {"account": {"login": "PostHog", "type": "Organization"}}
        )
        integration = Integration.objects.create(
            team=self.team,
            kind="github",
            config={"installation_id": "12345", "account": {"name": "12345", "type": None}},
            sensitive_config={"access_token": "ghs_token"},
            integration_id="12345",
        )

        row = self._list_github_row(client, integration.id)

        assert row["display_name"] == "PostHog"
        assert row["config"]["account"] == {"name": "PostHog", "type": "Organization"}
        mock_client_request.assert_called_once_with("installations/12345")


class TestGitHubIntegrationUninstall:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    def _create_github_integration(self, installation_id: str = "12345") -> Integration:
        return Integration.objects.create(
            team=self.team,
            kind="github",
            config={"installation_id": installation_id},
            sensitive_config={"access_token": "ghs_token"},
            integration_id=installation_id,
            created_by=self.user,
        )

    @patch("posthog.api.integration.GitHubIntegration.uninstall_app_installation_status")
    def test_destroy_github_uninstalls_and_cleans_up_personal_when_last_team_reference(
        self, mock_uninstall, client: HttpClient
    ):
        mock_uninstall.return_value = "uninstalled"
        integration = self._create_github_integration("12345")
        personal = UserIntegration.objects.create(
            user=self.user, kind="github", integration_id="12345", config={}, sensitive_config={}
        )

        client.force_login(self.user)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        mock_uninstall.assert_called_once_with("12345")
        assert not Integration.objects.filter(id=integration.id).exists()
        # Last team reference removed → the App is uninstalled, so personal integrations go too.
        assert not UserIntegration.objects.filter(id=personal.id).exists()

    @patch("posthog.api.integration.GitHubIntegration.uninstall_app_installation_status")
    def test_destroy_github_skips_uninstall_when_other_team_reference_exists(self, mock_uninstall, client: HttpClient):
        integration = self._create_github_integration("12345")
        other_team = Team.objects.create(organization=self.organization, name="Other Team")
        Integration.objects.create(
            team=other_team, kind="github", integration_id="12345", config={}, sensitive_config={}
        )
        personal = UserIntegration.objects.create(
            user=self.user, kind="github", integration_id="12345", config={}, sensitive_config={}
        )

        client.force_login(self.user)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        mock_uninstall.assert_not_called()
        assert not Integration.objects.filter(id=integration.id).exists()
        # Another team still uses the installation, so it stays installed and personal survives.
        assert UserIntegration.objects.filter(id=personal.id).exists()

    @patch(
        "posthog.api.integration.GitHubIntegration.uninstall_app_installation_status",
        side_effect=Exception("GitHub API error"),
    )
    def test_destroy_github_still_deletes_when_uninstall_fails(self, _mock_uninstall, client: HttpClient):
        integration = self._create_github_integration("12345")

        client.force_login(self.user)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=integration.id).exists()

    @pytest.mark.parametrize(
        "task_title,expected_runs",
        [
            ("Fix the login redirect", 'the in-progress background agent task "Fix the login redirect"'),
            (
                "[sandbox_prompt:signals_scout:signals-scout-first-report] Find a first report",
                "an in-progress signals scout run",
            ),
            ("[sandbox_prompt:repo_selection] Select the repository", "an in-progress background agent task"),
            (None, "an in-progress background agent task"),
        ],
    )
    @patch("posthog.api.integration.GitHubIntegration.uninstall_app_installation_status")
    @patch("posthog.api.integration.get_in_progress_runs_for_github_integration")
    def test_destroy_github_blocked_while_background_agent_runs_in_progress(
        self, mock_count, _mock_uninstall, client: HttpClient, task_title: str | None, expected_runs: str
    ):
        integration = self._create_github_integration("12345")
        _mock_uninstall.return_value = "uninstalled"
        task_id = uuid4()
        mock_count.return_value = InProgressGithubRunsDTO(count=3, oldest_task_id=task_id, oldest_task_title=task_title)

        client.force_login(self.user)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == (
            f"This GitHub integration is being used by {expected_runs} "
            f"({settings.SITE_URL}/project/{self.team.pk}/ai?task={task_id}) and 2 other runs. "
            "Wait for them to finish or cancel them before disconnecting it."
        )
        assert Integration.objects.filter(id=integration.id).exists()
        mock_count.assert_called_once_with(team_id=self.team.pk, integration_id=integration.id, user_id=self.user.id)

        mock_count.return_value = InProgressGithubRunsDTO(count=0)
        response = client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=integration.id).exists()


class TestIntegrationDeletionWorkflowGuard:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )
        self.integration = Integration.objects.create(
            team=self.team,
            kind="email",
            config={"email": "noreply@posthog.com", "name": "Test", "domain": "posthog.com", "verified": True},
            created_by=self.user,
        )

    def _email_actions(self, integration_id: int) -> list[dict]:
        return [
            {"id": "trigger_node", "name": "Trigger", "type": "trigger", "config": {"type": "event", "filters": {}}},
            {
                "id": "action_email_1",
                "name": "Welcome Email",
                "type": "function_email",
                "config": {
                    "inputs": {
                        "email": {
                            "value": {
                                "to": {"email": "{{ person.properties.email }}", "name": ""},
                                "from": {"integrationId": integration_id},
                                "subject": "Welcome!",
                                "html": "",
                                "text": "",
                            }
                        }
                    }
                },
            },
        ]

    def _create_flow(self, status: str = "active", actions: list | None = None) -> WorkflowSummary:
        return create_workflow_for_test(
            team_id=self.team.id,
            name="Welcome Email Sequence",
            status=status,
            actions=actions if actions is not None else self._email_actions(self.integration.id),
            edges=[],
        )

    def _delete(self, client: HttpClient):
        client.force_login(self.user)
        return client.delete(f"/api/environments/{self.team.pk}/integrations/{self.integration.id}/")

    def test_destroy_blocked_when_active_workflow_references_integration(self, client: HttpClient):
        self._create_flow()

        response = self._delete(client)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Welcome Email Sequence" in response.content.decode()
        assert Integration.objects.filter(id=self.integration.id).exists()

    def test_destroy_blocked_when_active_workflow_sender_rotation_references_integration(self, client: HttpClient):
        actions = self._email_actions(self.integration.id + 1)
        actions[1]["config"]["inputs"]["email"]["value"]["from"]["integrationIds"] = [
            self.integration.id + 1,
            self.integration.id,
        ]
        self._create_flow(actions=actions)

        response = self._delete(client)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Welcome Email Sequence" in response.content.decode()
        assert Integration.objects.filter(id=self.integration.id).exists()

    @pytest.mark.parametrize("flow_status", ["draft", "archived"])
    def test_destroy_allowed_when_workflow_not_active(self, flow_status: str, client: HttpClient):
        self._create_flow(status=flow_status)

        with patch("posthog.api.integration.EmailIntegration"):
            response = self._delete(client)

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=self.integration.id).exists()

    def test_destroy_allowed_when_workflow_references_other_integration(self, client: HttpClient):
        self._create_flow(actions=self._email_actions(self.integration.id + 1))

        with patch("posthog.api.integration.EmailIntegration"):
            response = self._delete(client)

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=self.integration.id).exists()

    @pytest.mark.parametrize(
        "reference_kind,template_id",
        [
            # Bare-ID inputs are only identifiable as integrations via the template's inputs_schema
            ("bare_id_via_schema", "template-test-slack"),
            # Dict-form inputs are caught by the recursive config walk, no template needed
            ("dict_value", "template-unknown"),
        ],
    )
    def test_destroy_blocked_when_function_action_references_integration(
        self, reference_kind: str, template_id: str, client: HttpClient
    ):
        input_value: int | dict
        if reference_kind == "bare_id_via_schema":
            HogFunctionTemplate.objects.create(
                template_id=template_id,
                sha="abc123",
                name="Slack",
                code="return event",
                inputs_schema=[{"key": "slack_workspace", "type": "integration", "label": "Slack workspace"}],
                type="destination",
            )
            input_value = self.integration.id
        else:
            input_value = {"integrationId": self.integration.id}
        self._create_flow(
            actions=[
                {
                    "id": "action_function_1",
                    "name": "Notify Slack",
                    "type": "function",
                    "config": {
                        "template_id": template_id,
                        "inputs": {"slack_workspace": {"value": input_value}},
                    },
                },
            ]
        )

        response = self._delete(client)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert Integration.objects.filter(id=self.integration.id).exists()

    def test_destroy_survives_deeply_nested_action_config(self, client: HttpClient):
        nested: dict = {"integrationId": self.integration.id}
        for _ in range(1500):
            nested = {"_x": nested}
        self._create_flow(
            actions=[{"id": "action_function_1", "name": "Evil", "type": "function", "config": {"inputs": nested}}]
        )

        with patch("posthog.api.integration.EmailIntegration"):
            response = self._delete(client)

        # The reference sits beyond the traversal depth cap: deletion proceeds rather than 500ing
        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=self.integration.id).exists()

    @pytest.mark.parametrize(
        "action_type,config",
        [
            # Non-function actions don't consume integrations
            ("delay", {"duration": "5m"}),
            # Function actions only consume integrations via config.inputs
            ("function", {"template_id": "template-unknown", "inputs": {}}),
        ],
    )
    def test_destroy_allowed_when_integration_id_in_non_consuming_config(
        self, action_type: str, config: dict, client: HttpClient
    ):
        config = {**config, "integrationId": self.integration.id}
        self._create_flow(actions=[{"id": "action_1", "name": "Planted", "type": action_type, "config": config}])

        with patch("posthog.api.integration.EmailIntegration"):
            response = self._delete(client)

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=self.integration.id).exists()


class TestIntegrationDeletionHogFunctionGuard:
    @pytest.fixture(autouse=True)
    def setup_integration(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )
        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            config={"team": {"id": "T123", "name": "Test workspace"}},
            created_by=self.user,
        )

    def _create_function(
        self,
        *,
        enabled: bool = True,
        deleted: bool = False,
        input_value: int | dict | None = None,
        input_type: str = "integration",
        name: str = "Slack notifier",
    ) -> HogFunction:
        return HogFunction.objects.create(
            team=self.team,
            name=name,
            type="destination",
            hog="return event",
            enabled=enabled,
            deleted=deleted,
            inputs_schema=[{"key": "slack_workspace", "type": input_type, "label": "Slack workspace"}],
            inputs={
                "slack_workspace": {"value": input_value if input_value is not None else self.integration.id},
            },
        )

    def _delete(self, client: HttpClient):
        client.force_login(self.user)
        return client.delete(f"/api/environments/{self.team.pk}/integrations/{self.integration.id}/")

    @pytest.mark.parametrize("value_form", ["bare_id", "dict_value"])
    def test_destroy_blocked_when_enabled_function_references_integration(self, value_form: str, client: HttpClient):
        input_value: int | dict = (
            self.integration.id if value_form == "bare_id" else {"integrationId": self.integration.id}
        )
        self._create_function(input_value=input_value)

        response = self._delete(client)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Slack notifier" in response.content.decode()
        assert Integration.objects.filter(id=self.integration.id).exists()

    @pytest.mark.parametrize("enabled,deleted", [(False, False), (True, True)])
    def test_destroy_allowed_when_function_disabled_or_deleted(self, enabled: bool, deleted: bool, client: HttpClient):
        self._create_function(enabled=enabled, deleted=deleted)

        response = self._delete(client)

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=self.integration.id).exists()

    def test_destroy_allowed_when_function_references_other_integration(self, client: HttpClient):
        self._create_function(input_value=self.integration.id + 1)

        response = self._delete(client)

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=self.integration.id).exists()

    @pytest.mark.parametrize("input_type,value_form", [("string", "bare_id"), ("json", "dict_value")])
    def test_destroy_allowed_when_integration_id_in_non_integration_input(
        self, input_type: str, value_form: str, client: HttpClient
    ):
        # A matching ID in an input the runtime never resolves as an integration must not block deletion
        input_value: int | dict = (
            self.integration.id if value_form == "bare_id" else {"integrationId": self.integration.id}
        )
        self._create_function(input_type=input_type, input_value=input_value)

        response = self._delete(client)

        assert response.status_code == status.HTTP_204_NO_CONTENT
        assert not Integration.objects.filter(id=self.integration.id).exists()

    def test_destroy_blocked_message_includes_workflows_and_functions(self, client: HttpClient):
        self._create_function(name="Slack notifier")
        create_workflow_for_test(
            team_id=self.team.id,
            name="Slack flow",
            status="active",
            actions=[
                {
                    "id": "action_function_1",
                    "name": "Notify",
                    "type": "function",
                    "config": {"inputs": {"slack_workspace": {"value": {"integrationId": self.integration.id}}}},
                }
            ],
            edges=[],
        )

        response = self._delete(client)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        content = response.content.decode()
        assert "Slack flow" in content
        assert "Slack notifier" in content
        assert Integration.objects.filter(id=self.integration.id).exists()

    def test_destroy_blocked_message_includes_batch_exports(self, client: HttpClient):
        batch_exports_testing.create_batch_export(
            self.team.id,
            name="Test batch export",
            destination_type=BatchExportDestinationType.AWS_S3,
            destination_config={},
            integration_id=self.integration.id,
        )

        response = self._delete(client)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        content = response.content.decode()
        assert "Test batch export" in content
        assert Integration.objects.filter(id=self.integration.id).exists()

    def test_destroy_blocked_when_a_warehouse_destination_writes_through_the_integration(self, client: HttpClient):
        destination = ExternalDataDestination.objects.for_team(self.team.id).create(
            team_id=self.team.id,
            type=ExternalDataDestination.Type.POSTGRES,
            name="private_destination_name",
            integration_id=self.integration.id,
        )

        response = self._delete(client)

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        content = response.content.decode()
        assert "data warehouse destinations: 1" in content
        assert "private_destination_name" not in content
        destination.refresh_from_db()
        assert destination.integration_id == self.integration.id


class TestIntegrationRequestAccessAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        # The endpoint is members-only, so default the requester to a plain member.
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

    def _url(self) -> str:
        return f"/api/projects/{self.team.id}/integrations/request_access/"

    @patch("posthog.api.integration.report_user_action")
    @patch("posthog.api.integration.send_integration_access_request")
    def test_member_can_request_access(self, mock_task, mock_report):
        response = self.client.post(self._url(), {"kind": "slack", "reason": "We need Slack alerts"}, format="json")

        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {"success": True}
        mock_task.delay.assert_called_once_with(
            team_id=self.team.id,
            requesting_user_id=self.user.id,
            kind="slack",
            reason="We need Slack alerts",
        )
        mock_report.assert_called_once_with(
            self.user,
            "integration access requested",
            {
                "integration_kind": "slack",
                "requester_level": OrganizationMembership.Level.MEMBER,
                "reason_length": len("We need Slack alerts"),
            },
            team=self.team,
            request=ANY,
        )

    @parameterized.expand(
        [
            ("admin", OrganizationMembership.Level.ADMIN),
            ("owner", OrganizationMembership.Level.OWNER),
        ]
    )
    @patch("posthog.api.integration.report_user_action")
    @patch("posthog.api.integration.send_integration_access_request")
    def test_admins_cannot_request_access(self, _name, level, mock_task, mock_report):
        self.organization_membership.level = level
        self.organization_membership.save()

        response = self.client.post(
            self._url(), {"kind": "github", "reason": "Link issues from error tracking"}, format="json"
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        mock_task.delay.assert_not_called()
        mock_report.assert_not_called()

    @parameterized.expand(
        [
            ("missing_reason", {"kind": "slack"}),
            ("blank_reason", {"kind": "slack", "reason": "   "}),
            ("missing_kind", {"reason": "We need it"}),
            ("invalid_kind", {"kind": "not-a-real-kind", "reason": "We need it"}),
        ]
    )
    @patch("posthog.api.integration.report_user_action")
    @patch("posthog.api.integration.send_integration_access_request")
    def test_invalid_payload_is_rejected(self, _name, payload, mock_task, mock_report):
        response = self.client.post(self._url(), payload, format="json")

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        mock_task.delay.assert_not_called()
        mock_report.assert_not_called()


class TestApplePushIntegrationAPI(APIBaseTest):
    @parameterized.expand(
        [
            ("numeric_team_id", "team_id_apple", 12345),
            ("object_signing_key", "signing_key", {"pem": "-----BEGIN PRIVATE KEY-----"}),
        ]
    )
    def test_rejects_a_config_field_that_is_not_a_string(self, _name, field, value):
        # `config` is a JSON field, so nothing types what a client posts into it. A wrong type has
        # to read as a validation error, not as a server error.
        response = self.client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "apns",
                "config": {
                    "signing_key": "-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----",
                    "key_id": "KEY1",
                    "team_id_apple": "TEAM123",
                    "bundle_id": "com.example.app",
                    field: value,
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
        assert not Integration.objects.filter(team=self.team, kind="apns").exists()


class TestPushIdentityVerificationAPI(APIBaseTest):
    def setUp(self):
        super().setUp()
        # Setting the policy requires admin, and the base test user is a plain member.
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()

    @parameterized.expand([("with_a_public_key", True), ("without_a_public_key", False)])
    @patch("posthog.models.integration.push.GoogleRequest")
    @patch("posthog.models.integration.push.service_account.Credentials.from_service_account_info")
    def test_setting_the_mode_reaches_the_integration(
        self, _name: str, with_public_key: bool, mock_from_sa: MagicMock, _mock_google_request: MagicMock
    ) -> None:
        # The serializer builds each provider's arguments from named config fields, so a key it doesn't
        # know about is dropped before it ever reaches the integration. That silently made the setup
        # UI's toggle inert; this covers the plumbing rather than just the model helper underneath it.
        credentials = MagicMock()
        credentials.token = "access-token"
        credentials.expiry.timestamp.return_value = time.time() + 3600
        mock_from_sa.return_value = credentials

        response = self.client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "firebase",
                "config": {
                    "key_info": {
                        "type": "service_account",
                        "project_id": "my-firebase-project",
                        "token_uri": "https://oauth2.googleapis.com/token",
                    },
                    "push_identity_verification": "required",
                    **({"push_identity_public_keys": [_p256_public_pem()]} if with_public_key else {}),
                },
            },
            format="json",
        )

        if not with_public_key:
            # Verification checks tokens against a public key only, so without one every device is refused.
            assert response.status_code == status.HTTP_400_BAD_REQUEST, response.content
            assert not Integration.objects.filter(team=self.team, kind="firebase").exists()
            return
        assert response.status_code == status.HTTP_201_CREATED, response.content
        integration = Integration.objects.get(team=self.team, kind="firebase")
        assert integration.config["push_identity_verification"] == "required"


@patch("posthog.rate_limit.is_rate_limit_enabled", return_value=True)
@patch("posthog.rate_limit.EmailSenderCreateThrottle.rate", new="2/hour")
@patch("products.workflows.backend.facade.api.get_ses_mail_from_subdomain", return_value=None)
@patch("products.workflows.backend.facade.api.create_ses_email_domain")
class TestEmailSenderCreateRateLimit(APIBaseTest):
    def _add_sender(self, team: Team, email: str) -> int:
        response = self.client.post(
            f"/api/environments/{team.pk}/integrations",
            {"kind": "email", "config": {"email": email, "name": "Sender", "provider": "ses"}},
            format="json",
        )
        return response.status_code

    @patch("posthog.models.integration.aws.validate_aws_credentials", return_value="123456789012")
    def test_email_sender_creation_is_limited_per_organization(self, *_mocks):
        other_team = Team.objects.create(organization=self.organization, name="other team")
        teammate = User.objects.create_and_join(self.organization, "teammate@example.com", None)
        assert self._add_sender(self.team, "a@example.com") == status.HTTP_201_CREATED
        self.client.force_login(teammate)
        assert self._add_sender(other_team, "b@example.com") == status.HTTP_201_CREATED
        assert self._add_sender(self.team, "c@example.com") == status.HTTP_429_TOO_MANY_REQUESTS
        assert not Integration.objects.filter(kind="email", integration_id="c@example.com").exists()

        other_kind = self.client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "aws-s3",
                "config": {"name": "aws", "aws_access_key_id": "AKIAEXAMPLE", "aws_secret_access_key": "x"},
            },
            format="json",
        )
        assert other_kind.status_code == status.HTTP_201_CREATED, other_kind.content

        other_organization = Organization.objects.create(name="other organization")
        outsider_team = Team.objects.create(organization=other_organization, name="outsider team")
        self.client.force_login(User.objects.create_and_join(other_organization, "outsider@example.com", None))
        assert self._add_sender(outsider_team, "d@other.example.com") == status.HTTP_201_CREATED


class TestIntegrationMembershipPermissions(APIBaseTest):
    def setUp(self):
        super().setUp()
        # A plain project member can add integrations and manage only the personal integrations they connected.
        self.organization_membership.level = OrganizationMembership.Level.MEMBER
        self.organization_membership.save()

    @patch("posthog.models.integration.aws.validate_aws_credentials", return_value="123456789012")
    def test_member_can_create_integration(self, _mock_validate):
        response = self.client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "aws-s3",
                "config": {"name": "prod-aws", "aws_access_key_id": "AKIAEXAMPLE", "aws_secret_access_key": "secret"},
            },
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert Integration.objects.filter(id=response.json()["id"], team=self.team).exists()

    def test_member_cannot_delete_integration(self):
        integration = Integration.objects.create(team=self.team, kind="slack", integration_id="T123", config={})

        response = self.client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert Integration.objects.filter(id=integration.id).exists()

    @parameterized.expand(
        [
            ("google_calendar", Integration.IntegrationKind.GOOGLE_CALENDAR, "google-user-1", {}),
            ("posthog_connection", "posthog", "EU:member", {"region": "EU"}),
        ]
    )
    def test_member_can_delete_own_personal_integration(
        self, _name: str, kind: str, integration_id: str, config: dict[str, Any]
    ) -> None:
        integration = Integration.objects.create(
            team=self.team, kind=kind, integration_id=integration_id, config=config, created_by=self.user
        )

        response = self.client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_204_NO_CONTENT, response.content
        assert not Integration.objects.filter(id=integration.id).exists()

    @parameterized.expand(
        [
            # Another member's Google account is visible to the team but only its creator can remove it.
            ("google_calendar", Integration.IntegrationKind.GOOGLE_CALENDAR, {}, status.HTTP_403_FORBIDDEN),
            # Another member's PostHog connection is hidden from everyone but its creator.
            ("posthog_connection", "posthog", {"region": "EU"}, status.HTTP_404_NOT_FOUND),
        ]
    )
    def test_member_cannot_delete_another_members_personal_integration(
        self, _name: str, kind: str, config: dict[str, Any], expected_status: int
    ) -> None:
        creator = User.objects.create_and_join(self.organization, "integration-owner@example.com", "test")
        integration = Integration.objects.create(
            team=self.team, kind=kind, integration_id="other-member", config=config, created_by=creator
        )

        response = self.client.delete(f"/api/environments/{self.team.pk}/integrations/{integration.id}/")

        assert response.status_code == expected_status, response.content
        assert Integration.objects.filter(id=integration.id).exists()

    @override_settings(
        GOOGLE_CALENDAR_APP_CLIENT_ID="google-calendar-client-id",
        GOOGLE_CALENDAR_APP_CLIENT_SECRET="google-calendar-client-secret",
    )
    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_member_can_reconnect_own_google_calendar_integration(self, mock_oauth_response: MagicMock) -> None:
        integration = Integration.objects.create(
            team=self.team,
            kind=Integration.IntegrationKind.GOOGLE_CALENDAR,
            integration_id="google-user-3",
            created_by=self.user,
        )
        mock_oauth_response.return_value = integration

        response = self.client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": Integration.IntegrationKind.GOOGLE_CALENDAR, "config": {"state": "state", "code": "code"}},
            format="json",
        )

        assert response.status_code == status.HTTP_201_CREATED, response.content
        assert response.json()["id"] == integration.id

    @patch("posthog.api.integration.OauthIntegration.integration_from_oauth_response")
    def test_member_cannot_reconnect_another_members_google_calendar_integration(
        self, mock_oauth_response: MagicMock
    ) -> None:
        creator = User.objects.create_and_join(self.organization, "other-calendar-owner@example.com", "test")
        integration = Integration.objects.create(
            team=self.team,
            kind=Integration.IntegrationKind.GOOGLE_CALENDAR,
            integration_id="google-user-4",
            created_by=creator,
        )
        mock_oauth_response.return_value = integration

        response = self.client.post(
            f"/api/environments/{self.team.pk}/integrations/",
            {"kind": Integration.IntegrationKind.GOOGLE_CALENDAR, "config": {"state": "state", "code": "code"}},
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        integration.refresh_from_db()
        assert integration.created_by_id == creator.id

    @parameterized.expand(["required", "disabled"])
    def test_member_cannot_set_push_identity_verification(self, mode):
        # Creating a *new* APNs integration sidesteps the overwrite check below, because a different
        # Apple team id makes a different integration_id. But the push endpoint resolves the strictest
        # verification mode across every integration sharing a bundle_id, so a member could otherwise
        # set `required` on a lookalike and block the real app's device registrations.
        #
        # `disabled` is rejected too: the overwrite check reads existing ids before the write, so a
        # member racing the first setup would look like a create and could land `disabled` over a
        # policy an admin had just written.
        Integration.objects.create(
            team=self.team,
            kind="apns",
            integration_id="REALTEAM.com.example.app",
            config={"bundle_id": "com.example.app", "team_id": "REALTEAM", "key_id": "KEY1"},
            sensitive_config={},
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "apns",
                "config": {
                    "signing_key": "-----BEGIN PRIVATE KEY-----\nfake\n-----END PRIVATE KEY-----",
                    "key_id": "KEY2",
                    "team_id_apple": "ATTACKER",
                    "bundle_id": "com.example.app",
                    "push_identity_verification": mode,
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        assert not Integration.objects.filter(team=self.team, integration_id="ATTACKER.com.example.app").exists()

    def test_member_cannot_overwrite_existing_integration(self):
        # POST is an upsert (update_or_create keyed on team/kind/integration_id), so re-submitting the
        # same resource edits an existing integration. Members may add a new one, but overwriting an
        # existing one is an edit and requires admin — the write must roll back, leaving config intact.
        email = "svc@proj.iam.gserviceaccount.com"
        existing = Integration.objects.create(
            team=self.team,
            kind="google-cloud-service-account",
            integration_id=f"{email}-{self.team.pk}-key-file",
            config={"project_id": "original-project", "service_account_email": email},
            sensitive_config={"private_key": "orig", "private_key_id": "orig", "token_uri": "orig"},
        )

        response = self.client.post(
            f"/api/environments/{self.team.pk}/integrations",
            {
                "kind": "google-cloud-service-account",
                "config": {
                    "service_account_email": email,
                    "project_id": "hijacked-project",
                    "private_key": "new",
                    "private_key_id": "new",
                    "token_uri": "https://oauth2.googleapis.com/token",
                },
            },
            format="json",
        )

        assert response.status_code == status.HTTP_403_FORBIDDEN, response.content
        existing.refresh_from_db()
        assert existing.config["project_id"] == "original-project"
        assert Integration.objects.filter(team=self.team, kind="google-cloud-service-account").count() == 1


class TestPosthogConnectAuthorize:
    @pytest.fixture(autouse=True)
    def setup_environment(self, db):
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create_and_join(
            self.organization, "test@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )

    def _authorize(self, client: HttpClient, **params):
        return client.get(f"/api/environments/{self.team.pk}/integrations/authorize/", {"kind": "posthog", **params})

    def test_rejects_unknown_region(self, client: HttpClient):
        client.force_login(self.user)
        response = self._authorize(client, region="MARS", scopes="task:read")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "region must be one of" in response.json()["detail"]

    def test_rejects_missing_region(self, client: HttpClient):
        client.force_login(self.user)
        response = self._authorize(client, scopes="task:read")
        assert response.status_code == status.HTTP_400_BAD_REQUEST

    def test_rejects_unknown_scope(self, client: HttpClient):
        client.force_login(self.user)
        # A made-up scope is never user-grantable, so it is rejected regardless of the widened set.
        response = self._authorize(client, region="EU", scopes="totally:fake")
        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert "Unsupported connection scopes" in response.json()["detail"]

    @override_settings(
        POSTHOG_CONNECT_BASE_URL_EU="https://eu.posthog.com",
        POSTHOG_CONNECT_OAUTH_CLIENT_ID_EU="eu-client-id",
        POSTHOG_CONNECT_OAUTH_CLIENT_SECRET_EU="eu-secret",
    )
    def test_valid_request_redirects_to_target_region(self, client: HttpClient):
        client.force_login(self.user)
        response = self._authorize(client, region="EU", scopes="task:read,task:write")
        assert response.status_code == status.HTTP_302_FOUND
        assert response.headers["Location"].startswith("https://eu.posthog.com/oauth/authorize?")
        assert any(name.startswith("ph_oauth_state_") for name in client.cookies)

    @override_settings(
        POSTHOG_CONNECT_BASE_URL_EU="https://eu.posthog.com",
        POSTHOG_CONNECT_OAUTH_CLIENT_ID_EU="eu-client-id",
        POSTHOG_CONNECT_OAUTH_CLIENT_SECRET_EU="eu-secret",
    )
    def test_parallel_flows_keep_their_own_state_cookie(self, client: HttpClient):
        client.force_login(self.user)
        tokens = []
        for _ in range(2):
            response = self._authorize(client, region="EU", scopes="task:read")
            assert response.status_code == status.HTTP_302_FOUND
            state = parse_qs(urlparse(response.headers["Location"]).query)["state"][0]
            tokens.append(parse_qs(state)["token"][0])

        assert tokens[0] != tokens[1]
        for token in tokens:
            assert client.cookies[f"ph_oauth_state_{token[:16]}"].value == token

    @override_settings(
        POSTHOG_CONNECT_BASE_URL_EU="https://eu.posthog.com",
        POSTHOG_CONNECT_OAUTH_CLIENT_ID_EU="eu-client-id",
        POSTHOG_CONNECT_OAUTH_CLIENT_SECRET_EU="eu-secret",
    )
    def test_read_only_preset_requests_only_read_scopes(self, client: HttpClient):
        from urllib.parse import parse_qs, urlparse

        client.force_login(self.user)
        response = self._authorize(client, region="EU", scopes="read_only")
        assert response.status_code == status.HTTP_302_FOUND
        requested = parse_qs(urlparse(response.headers["Location"]).query)["scope"][0].split()
        assert requested, "expected some scopes"
        # Only :read scopes plus the auto-added identity scopes; no :write.
        assert not any(s.endswith(":write") for s in requested)
        assert "openid" in requested and "email" in requested


class TestPosthogConnectionListScoping:
    @pytest.fixture(autouse=True)
    def setup_environment(self, db, settings):
        # A `posthog` connection's display_name resolves its target region's OAuth config, so configure
        # EU here (mirrors the authorize tests) or listing it 500s.
        settings.POSTHOG_CONNECT_BASE_URL_EU = "https://eu.posthog.com"
        settings.POSTHOG_CONNECT_OAUTH_CLIENT_ID_EU = "eu-client-id"
        settings.POSTHOG_CONNECT_OAUTH_CLIENT_SECRET_EU = "eu-secret"
        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.owner = User.objects.create_and_join(
            self.organization, "owner@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )
        self.other = User.objects.create_and_join(
            self.organization, "other@posthog.com", "test", level=OrganizationMembership.Level.ADMIN
        )
        self.connection = Integration.objects.create(
            team=self.team, kind="posthog", integration_id="EU:owner", created_by=self.owner, config={"region": "EU"}
        )
        # A team-shared kind that any member is meant to see; github serializes without OAuth config.
        self.github = Integration.objects.create(
            team=self.team, kind="github", integration_id="gh-1", created_by=self.owner, config={"installation_id": "1"}
        )

    def _list_ids(self, client: HttpClient) -> set[int]:
        response = client.get(f"/api/environments/{self.team.pk}/integrations/")
        assert response.status_code == status.HTTP_200_OK
        return {r["id"] for r in response.json()["results"]}

    def test_other_member_cannot_see_another_users_connection(self, client: HttpClient):
        # A `posthog` connection is only usable by its creator and carries their personal target
        # metadata, so it must not leak to other members via the list endpoint. Team-shared kinds stay.
        client.force_login(self.other)
        ids = self._list_ids(client)
        assert self.connection.id not in ids
        assert self.github.id in ids

    def test_creator_still_sees_their_connection(self, client: HttpClient):
        client.force_login(self.owner)
        assert self.connection.id in self._list_ids(client)


class TestIntegrationSerializerFilesWriteRequestable(APIBaseTest):
    @parameterized.expand(
        [
            ("slack_requests_files_write", "slack", "chat:write,files:write", True),
            ("slack_does_not_request_files_write", "slack", "chat:write", False),
            ("non_slack_is_never_requestable", "github", "chat:write,files:write", False),
        ]
    )
    def test_files_write_requestable(self, _name, kind, requested_scope, expected):
        config = {"team": {"name": "Test Workspace"}} if kind == "slack" else {"installation_id": "12345"}
        integration = Integration.objects.create(team=self.team, kind=kind, config=config)
        with (
            self.settings(
                SLACK_APP_CLIENT_ID="test-client-id",
                SLACK_APP_CLIENT_SECRET="test-client-secret",
                SLACK_APP_SIGNING_SECRET="test-signing-secret",
            ),
            patch("posthog.api.integration.POSTHOG_SLACK_SCOPE", requested_scope),
        ):
            response = self.client.get(f"/api/environments/{self.team.id}/integrations/{integration.id}/")

        assert response.status_code == status.HTTP_200_OK
        assert response.json()["files_write_requestable"] is expected


@time_machine.travel("2026-01-15T12:00:00Z", tick=False)
class TestGitHubDiscoveryAudit(APIBaseTest):
    def setUp(self) -> None:
        super().setUp()
        self.organization.memberships.filter(user=self.user).update(level=OrganizationMembership.Level.ADMIN)

    @patch("posthog.api.github_callback.personal_state.github_request")
    def test_discovery_records_the_usable_credential_and_keeps_siblings_on_failure(
        self, github_request_mock: MagicMock
    ) -> None:
        older = UserIntegration.objects.create(
            user=self.user,
            kind="github",
            integration_id="9001",
            config={"github_user": {"login": "synthetic-reader", "id": 101}, "credential_version": "version-a"},
            sensitive_config={"user_access_token": "synthetic-private-token"},
        )
        UserIntegration.objects.create(
            user=self.user,
            kind="github",
            integration_id="9002",
            config={},
            sensitive_config={"access_token": "synthetic-unusable-token"},
        )
        sibling = Team.objects.create(organization=self.organization, name="Synthetic project")
        Integration.objects.create(
            team=sibling,
            kind="github",
            integration_id="9003",
            config={"installation_id": "9003", "account": {"name": "synthetic-owner"}},
        )
        github_request_mock.return_value = MagicMock(
            status_code=200,
            headers={"X-GitHub-Request-Id": "synthetic-request"},
            json=lambda: {
                "installations": [{"id": 9004, "account": {"login": "synthetic-external", "type": "Organization"}}]
            },
        )
        with capture_logs() as captured:
            response = self.client.get(f"/api/projects/{self.team.id}/integrations/github/available_installations/")
        assert response.status_code == 200
        assert response["Cache-Control"] == "private, no-store"
        assert response.json()["personal_github_login"] == "synthetic-reader"
        assert response.json()["personal_discovery_status"] == "ok"
        assert not ActivityLog.objects.filter(activity="github_diagnostic").exists()
        selected = next(entry for entry in captured if entry["event"] == "discovery_credential_selected")
        assert selected["personal_integration_id"] == str(older.pk)
        assert "synthetic-private-token" not in json.dumps(captured, default=str)
        completed = next(entry for entry in captured if entry["event"] == "discovery_completed")
        assert completed["response"] == {
            **response.json(),
            "installation_count": len(response.json()["installations"]),
        }
        github_request_mock.return_value.status_code = 503
        response = self.client.get(f"/api/projects/{self.team.id}/integrations/github/available_installations/")
        assert response.json()["personal_discovery_status"] == "unavailable"
        assert [row["installation_id"] for row in response.json()["installations"]] == ["9003"]
        older.config["user_refresh_token_expires_at"] = 1
        older.save(update_fields=["config"])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.get(f"/api/projects/{self.team.id}/integrations/github/available_installations/")
        assert response.json()["personal_github_connected"] is False
        assert response.json()["personal_discovery_status"] == "not_connected"
        assert [row["installation_id"] for row in response.json()["installations"]] == ["9003"]

    @parameterized.expand([("uninstalled",), ("already_absent",), ("skipped",), ("failed",)])
    @patch("posthog.api.integration.GitHubIntegration.uninstall_app_installation_status")
    @patch("posthog.models.integration.github.GitHubIntegration.fetch_installation_access")
    def test_connection_history_survives_disconnect_without_exposing_diagnostics(
        self, outcome: str, fetch: MagicMock, uninstall: MagicMock
    ) -> None:
        fetch.return_value = GitHubInstallationAccess(
            installation_id="9005",
            installation_info={"account": {"login": "synthetic-owner", "type": "Organization"}},
            access_token="synthetic-installation-secret",
            token_expires_at=(timezone.now() + timedelta(hours=1)).isoformat(),
            repository_selection="selected",
        )
        uninstall.return_value = outcome
        with self.captureOnCommitCallbacks(execute=True):
            integration = GitHubIntegration.integration_from_installation_id("9005", self.team.id, self.user)
        integration_id = integration.id
        target = Team.objects.create(organization=self.organization, name="Synthetic target")
        discovered = self.client.get(f"/api/projects/{target.id}/integrations/github/available_installations/")
        assert [item["installation_id"] for item in discovered.json()["installations"]] == ["9005"]
        with self.captureOnCommitCallbacks(execute=True), capture_logs() as diagnostic_logs:
            response = self.client.delete(f"/api/projects/{self.team.id}/integrations/{integration_id}/")
        assert response.status_code == 204
        assert not Integration.objects.filter(pk=integration_id).exists()
        logs = ActivityLog.objects.filter(scope="Integration", item_id=str(integration_id))
        assert set(logs.values_list("activity", flat=True)) == {"created", "deleted", "github_diagnostic"}
        uninstall_log = next(
            log for log in logs if log.detail and log.detail["trigger"]["payload"]["event"] == "uninstall_completed"
        )
        assert uninstall_log.detail is not None
        assert uninstall_log.detail["trigger"]["payload"]["outcome"] == outcome
        assert "synthetic-installation-secret" not in json.dumps([log.detail for log in logs])
        assert "synthetic-installation-secret" not in json.dumps(diagnostic_logs, default=str)
        self.user.is_staff = False
        assert set(apply_activity_visibility_restrictions(logs, self.user).values_list("activity", flat=True)) == {
            "created",
            "deleted",
        }
        self.user.is_staff = True
        assert apply_activity_visibility_restrictions(logs, self.user).count() == logs.count()
        refreshed = self.client.get(f"/api/projects/{target.id}/integrations/github/available_installations/")
        assert refreshed.json()["installations"] == []

    @patch("products.cdp.backend.internal_events.produce_internal_event")
    def test_invalid_credential_is_flagged_with_a_private_audit_record(self, produce: MagicMock) -> None:
        integration = UserIntegration.objects.create(
            user=self.user,
            kind="github",
            integration_id="9006",
            config={
                "originating_organization_id": str(self.organization.id),
                "github_user": {"id": 101, "login": "synthetic-reader"},
                "user_refresh_token_expires_at": 1,
                "user_token_refreshed_at": int(time.time()) - 7200,
            },
            sensitive_config={"user_access_token": "synthetic-private-secret"},
        )
        integration_id = str(integration.pk)
        with self.captureOnCommitCallbacks(execute=True):
            with self.assertRaises(ReauthorizationRequired):
                UserGitHubIntegration(
                    integration, source="test", priority=Priority.CRITICAL
                ).get_usable_user_access_token()
        log = ActivityLog.objects.get(item_id=integration_id, activity="github_diagnostic")
        assert log.team_id is None
        assert log.organization_id == self.organization.id
        assert log.detail is not None
        assert log.detail["trigger"]["payload"]["event"] == "credential_reauthorization_required"
        assert 7200 <= log.detail["trigger"]["payload"]["token_age_seconds"] < 7500
        assert UserIntegration.objects.filter(pk=integration_id).exists()
        assert "synthetic-private-secret" not in json.dumps(log.detail)
        produce.assert_not_called()

    def test_flagging_a_credential_deleted_by_a_disconnect_records_nothing(self) -> None:
        integration = UserIntegration.objects.create(
            user=self.user,
            kind="github",
            integration_id="9008",
            config={"originating_organization_id": str(self.organization.id)},
            sensitive_config={"user_access_token": "synthetic-private-secret"},
        )
        stale = UserGitHubIntegration(integration, source="test", priority=Priority.CRITICAL)
        UserIntegration.objects.filter(pk=integration.pk).delete()

        with self.captureOnCommitCallbacks(execute=True):
            stale._mark_needs_reauthorization("refresh rejected by GitHub: bad_refresh_token")

        assert not ActivityLog.objects.filter(item_id=str(integration.pk), activity="github_diagnostic").exists()

    def test_github_audit_filters_unknown_fields_from_discovery_logs(self) -> None:
        candidate = {"installation_id": "9007", "account_name": "synthetic-owner", "token": "synthetic-secret"}
        with capture_logs() as captured:
            GitHubAudit(organization_id=self.organization.id, team_id=self.team.id).record(
                "discovery_completed",
                discovery_id="synthetic-discovery",
                token="synthetic-secret",
                response={
                    "discovery_id": "synthetic-discovery",
                    "installations": [candidate],
                    "headers": {"authorization": "synthetic-secret"},
                    "config": {"token": "synthetic-secret"},
                },
            )
        completed = next(entry for entry in captured if entry["event"] == "discovery_completed")
        assert completed["response"]["installations"] == [
            {"installation_id": "9007", "account_name": "synthetic-owner"}
        ]
        assert "synthetic-secret" not in json.dumps(captured, default=str)

    @parameterized.expand([("discovery_completed",), ("discovery_candidates_filtered",)])
    def test_github_audit_caps_recorded_installations(self, event: str) -> None:
        entries = [
            {"installation_id": str(9100 + index), "source": "sibling"}
            for index in range(GitHubAuditPayload.MAX_RECORDED_INSTALLATIONS + 5)
        ]
        evidence = {"response": {"installations": entries}} if event == "discovery_completed" else {"filtered": entries}
        with capture_logs() as captured:
            GitHubAudit(organization_id=self.organization.id, team_id=self.team.id).record(
                event, discovery_id="synthetic-discovery", **evidence
            )
        payload = next(entry for entry in captured if entry["event"] == event)
        if event == "discovery_completed":
            count, recorded = payload["response"]["installation_count"], payload["response"]["installations"]
            expected = [{"installation_id": entry["installation_id"]} for entry in entries]
        else:
            count, recorded = payload["filtered_count"], payload["filtered"]
            expected = entries
        assert count == len(entries)
        assert recorded == expected[: GitHubAuditPayload.MAX_RECORDED_INSTALLATIONS]

    def test_discovery_logs_filtered_installations_once(self) -> None:
        for installation_id in ("9201", "9202", "9203"):
            Integration.objects.create(
                team=self.team,
                kind="github",
                integration_id=installation_id,
                config={"installation_id": installation_id, "account": {"name": "synthetic-owner"}},
            )
        with capture_logs() as captured:
            response = self.client.get(f"/api/projects/{self.team.id}/integrations/github/available_installations/")
        assert response.status_code == 200
        filtered_logs = [entry for entry in captured if entry["event"] == "discovery_candidates_filtered"]
        assert len(filtered_logs) == 1
        payload = filtered_logs[0]
        assert payload["filtered_count"] == 3
        assert {entry["reason"] for entry in payload["filtered"]} == {"current_project"}

    @parameterized.expand([({},), ({"installation_id": None},)])
    @patch("posthog.api.integration.link_existing_team_github_integration")
    def test_link_accepts_omitted_or_null_installation_id(self, payload: dict, link: MagicMock) -> None:
        link.return_value = Integration.objects.create(team=self.team, kind="github", integration_id="9008")
        response = self.client.post(f"/api/projects/{self.team.id}/integrations/github/link_existing/", payload)
        assert response.status_code == 200
        assert link.call_args.kwargs["installation_id_param"] is None


# Sources here point at rows by hand, so a raw save keeps the reference that the test sets.
@pytest.mark.raw_warehouse_source_credentials
class TestWarehouseSourceIntegrationKind(APIBaseTest):
    def _credentials_row(self, kind: str, auth_type: str = "credentials") -> IntegrationRecord:
        rows = IntegrationManager.source(kind)
        return (rows.token if auth_type == "token" else rows.credentials).create(
            self.team.id,
            external_id=str(uuid4()),
            config={WAREHOUSE_SOURCE_TYPE_CONFIG_KEY: "Postgres", "display_name": "Postgres (prod)"},
            sensitive_config={"fields": {"password": "fake-password"}},
        )

    def _source_pointing_at(
        self, integration: IntegrationRecord, team=None, deleted: bool = False, by_column: bool = False
    ) -> ExternalDataSource:
        return ExternalDataSource.objects.create(
            team=team or self.team,
            source_id=str(uuid4()),
            connection_id=str(uuid4()),
            status="Completed",
            source_type=ExternalDataSourceType.POSTGRES if by_column else ExternalDataSourceType.LINEAR,
            job_inputs={} if by_column else {"linear_integration_id": integration.id},
            credentials_integration_id=str(integration.id) if by_column else None,
            deleted=deleted,
        )

    @patch("posthog.api.integration.AnthropicIntegration")
    def test_detail_actions_do_not_reach_a_source_row_of_a_default_auth_type(self, anthropic: MagicMock) -> None:
        # `token` is the default auth type of `anthropic`, so only the source marker keeps the row out.
        row = self._credentials_row("anthropic", "token")

        response = self.client.get(f"/api/environments/{self.team.pk}/integrations/{row.id}/anthropic_managed_agents/")

        assert response.status_code == 404
        anthropic.assert_not_called()

    def test_typed_in_rows_are_listed_with_their_kind_and_auth_type(self) -> None:
        postgres = self._credentials_row("postgresql")
        stripe = self._credentials_row("stripe", "token")
        generated = self._credentials_row("ably", "token")

        listed = self.client.get(f"/api/projects/{self.team.id}/integrations/").json()["results"]

        by_id = {row["id"]: row for row in listed}
        assert {key: by_id[postgres.id][key] for key in ("kind", "auth_type", "display_name")} == {
            "kind": "postgresql",
            "auth_type": "credentials",
            "display_name": "Postgres (prod)",
        }
        assert (by_id[stripe.id]["kind"], by_id[stripe.id]["auth_type"]) == ("stripe", "token")
        assert (by_id[generated.id]["kind"], by_id[generated.id]["auth_type"]) == ("ably", "token")
        assert "fake-password" not in json.dumps(listed)
        assert self.client.get(f"/api/projects/{self.team.id}/integrations/{stripe.id}/").status_code == 200

    @parameterized.expand([("generated_kind", "ably"), ("unknown_kind", "not-a-kind")])
    def test_a_kind_outside_the_public_enum_cannot_be_created_or_filtered(self, _name: str, kind: str) -> None:
        response = self.client.post(
            f"/api/projects/{self.team.id}/integrations/", {"kind": kind, "config": {}}, format="json"
        )

        assert response.status_code == 400
        assert not Integration.objects._with_auth(AuthTypeSelector.ANY).filter(kind=kind).exists()
        assert self.client.get(f"/api/projects/{self.team.id}/integrations/?kind={kind}").status_code == 400

    @parameterized.expand(
        [
            ("referenced", "postgresql", "credentials", True, 400),
            ("unreferenced", "postgresql", "credentials", False, 204),
            # A typed-in row of an OAuth kind is deleted without the provider teardown.
            ("non_default_auth_type", "stripe", "token", False, 204),
        ]
    )
    def test_destroy_of_a_source_credentials_row(
        self, _name: str, kind: str, auth_type: str, referenced: bool, expected_status: int
    ) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        row = self._credentials_row(kind, auth_type)
        if referenced:
            source = self._source_pointing_at(row, by_column=True)
            source.prefix = "private_source_prefix"
            source.save(update_fields=["prefix"])

        response = self.client.delete(f"/api/projects/{self.team.id}/integrations/{row.id}/")

        assert response.status_code == expected_status
        assert IntegrationManager.any.with_source_rows().exists(self.team.id, external_id=row.integration_id) == (
            expected_status != 204
        )
        if referenced:
            detail = json.dumps(response.json())
            assert "data warehouse sources: 1" in detail
            assert "private_source_prefix" not in detail
            assert str(source.source_type) not in detail
            assert str(source.id) not in detail

    @parameterized.expand([("before_the_usage_check", "usages"), ("during_the_teardown", "delete")])
    def test_destroy_of_a_row_that_a_concurrent_request_deleted(self, _name: str, gone_at: str) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        row = self._credentials_row("postgresql")

        with (
            patch.object(IntegrationReader, "usages", return_value=[]),
            patch.object(IntegrationReader, gone_at, side_effect=IntegrationNotFound()),
        ):
            response = self.client.delete(f"/api/projects/{self.team.id}/integrations/{row.id}/")

        assert response.status_code == 204

    def test_destroy_checks_the_usages_once(self) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        row = self._credentials_row("postgresql")

        with patch("posthog.integrations.accessors.integration_usages", return_value=[]) as usages:
            response = self.client.delete(f"/api/projects/{self.team.id}/integrations/{row.id}/")

        assert response.status_code == 204
        assert usages.call_count == 1
        assert not IntegrationManager.any.with_source_rows().exists(self.team.id, external_id=row.integration_id)

    @parameterized.expand(
        [
            ("referenced", False, False, 400),
            ("referenced_by_deleted_source", True, False, 204),
            ("referenced_by_other_team", False, True, 204),
            ("unreferenced", None, False, 204),
        ]
    )
    def test_destroy_is_blocked_by_a_source_pointer(
        self, _name: str, source_deleted: bool | None, other_team: bool, expected_status: int
    ) -> None:
        self.organization_membership.level = OrganizationMembership.Level.ADMIN
        self.organization_membership.save()
        integration = Integration.objects.create(team=self.team, kind="linear", integration_id="L1")
        if source_deleted is not None:
            source_team = Team.objects.create(organization=self.organization, name="Other") if other_team else self.team
            self._source_pointing_at(integration, team=source_team, deleted=source_deleted)

        with patch("posthog.api.integration.OauthIntegration") as oauth:
            oauth.supported_kinds = []
            response = self.client.delete(f"/api/projects/{self.team.id}/integrations/{integration.id}/")

        assert response.status_code == expected_status
        assert IntegrationManager.any.exists(self.team.id, external_id="L1") == (expected_status == 400)
        if expected_status == 400:
            assert "data warehouse sources" in json.dumps(response.json())


class TestOauthTokenRefreshFailedResponse(APIBaseTest):
    @parameterized.expand(
        [
            ("linkedin-ads", "linkedin_ads_accounts"),
            ("google-ads", "google_accessible_accounts"),
        ]
    )
    def test_picker_answers_with_a_stable_code_when_the_token_cannot_be_refreshed(
        self, kind: str, picker_path: str
    ) -> None:
        integration = Integration.objects.create(
            team=self.team,
            kind=kind,
            integration_id="account-1",
            config={"expires_in": 3600, "refreshed_at": int(time.time())},
            sensitive_config={"access_token": "access", "refresh_token": "refresh"},
            errors=ERROR_TOKEN_REFRESH_FAILED,
        )

        response = self.client.get(f"/api/environments/{self.team.pk}/integrations/{integration.id}/{picker_path}/")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["code"] == "integration_token_refresh_failed"


@patch("posthog.models.integration.linkedin_ads.requests.request")
class TestLinkedInAdsAccounts(APIBaseTest):
    @parameterized.expand(
        [
            ("without_elements", 200, {"paging": {"start": 0}}, 200, {"adAccounts": []}),
            (
                "rate_limited",
                429,
                {"status": 429, "message": "Resource level throttle limit reached"},
                400,
                {"detail": "LinkedIn didn't return your ad accounts. Try again in a few minutes."},
            ),
        ]
    )
    def test_lists_ad_accounts_from_an_unexpected_linkedin_response(
        self,
        mock_request: MagicMock,
        _name: str,
        linkedin_status: int,
        linkedin_body: dict,
        expected_status: int,
        expected_body: dict,
    ) -> None:
        mock_request.return_value = MagicMock(status_code=linkedin_status, json=MagicMock(return_value=linkedin_body))
        integration = Integration.objects.create(
            team=self.team,
            kind="linkedin-ads",
            integration_id="linkedin-ads-1",
            config={"expires_in": 3600, "refreshed_at": int(time.time())},
            sensitive_config={"access_token": "access", "refresh_token": "refresh"},
        )

        response = self.client.get(f"/api/projects/{self.team.pk}/integrations/{integration.id}/linkedin_ads_accounts/")

        assert response.status_code == expected_status
        assert response.json().items() >= expected_body.items()


@override_settings(GOOGLE_ADS_DEVELOPER_TOKEN="dev_token")
@patch("tenacity.nap.time.sleep")
@patch("posthog.models.integration.google_ads.requests.request")
class TestGoogleAdsConversionActions(APIBaseTest):
    def _get_conversion_actions(self) -> Any:
        integration = Integration.objects.create(
            team=self.team,
            kind="google-ads",
            integration_id="google-ads-1",
            config={"expires_in": 3600, "refreshed_at": int(time.time())},
            sensitive_config={"access_token": "access", "refresh_token": "refresh"},
        )
        return self.client.get(
            f"/api/environments/{self.team.pk}/integrations/{integration.id}/google_conversion_actions/",
            {"customerId": "1234567890", "parentId": "6501924158"},
        )

    @staticmethod
    def _search_stream() -> MagicMock:
        stream = MagicMock(status_code=200)
        stream.json.return_value = [
            {
                "results": [
                    {
                        "conversionAction": {
                            "id": "111",
                            "name": "Purchase",
                            "resourceName": "customers/1234567890/conversionActions/111",
                        }
                    }
                ]
            }
        ]
        return stream

    @parameterized.expand([("first_attempt", False), ("after_one_read_timeout", True)])
    def test_lists_conversion_actions(
        self, mock_request: MagicMock, _sleep: MagicMock, _name: str, first_attempt_times_out: bool
    ) -> None:
        timeouts = [requests.exceptions.ReadTimeout("read timed out")] if first_attempt_times_out else []
        mock_request.side_effect = [*timeouts, self._search_stream()]

        response = self._get_conversion_actions()

        assert response.status_code == status.HTTP_200_OK
        assert response.json() == {
            "conversionActions": [
                {"id": "111", "name": "Purchase", "resourceName": "customers/1234567890/conversionActions/111"}
            ]
        }

    @patch("posthog.api.integration.capture_exception")
    def test_asks_the_user_to_try_again_when_every_attempt_times_out(
        self, mock_capture_exception: MagicMock, mock_request: MagicMock, _sleep: MagicMock
    ) -> None:
        timeout = requests.exceptions.ReadTimeout("read timed out")
        mock_request.side_effect = timeout

        response = self._get_conversion_actions()

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert response.json()["detail"] == "Google Ads did not respond in time. Try again."
        mock_capture_exception.assert_called_once_with(timeout)
