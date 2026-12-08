import time

from unittest.mock import patch

from django.apps import apps
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.test.client import RequestFactory
from django.utils import timezone

from parameterized import parameterized

from posthog.models.integration import Integration
from posthog.models.organization import Organization, OrganizationMembership
from posthog.models.team.team import Team
from posthog.models.user import User

from products.slack_app.backend.logic.shared_channels import SharedChannelAccess
from products.slack_app.backend.models import (
    SlackChannelSettings,
    SlackSettings,
    SlackThreadTaskMapping,
    SlackUserProfileCache,
    UntaggedFollowupMode,
)


class TestRouteThreadMessage(TestCase):
    """Untagged ``message`` events in already-tagged threads start the mention
    workflow immediately. Classifier + user resolution have moved inside the
    workflow so the webhook handler stays fast."""

    def setUp(self):
        from products.slack_app.backend.services.slack_scopes import REQUIRED_SLACK_SCOPES

        cache.clear()
        self.factory = RequestFactory()
        self.Task = apps.get_model("tasks", "Task")
        self.TaskRun = apps.get_model("tasks", "TaskRun")

        self.organization = Organization.objects.create(name="Test Org")
        self.team = Team.objects.create(organization=self.organization, name="Test Team")
        self.user = User.objects.create(email="alice@example.com", distinct_id="user-1")
        OrganizationMembership.objects.create(organization=self.organization, user=self.user)
        self.user.current_organization = self.organization
        self.user.current_team = self.team
        self.user.save()

        self.integration = Integration.objects.create(
            team=self.team,
            kind="slack",
            integration_id="T_SLACK",
            config={"scope": ",".join(sorted(REQUIRED_SLACK_SCOPES))},
            sensitive_config={"access_token": "xoxb-test"},
        )
        SlackUserProfileCache.objects.create(
            integration=self.integration,
            slack_user_id="U_ALICE",
            email="alice@example.com",
            display_name="Alice",
            real_name="Alice Example",
            refreshed_at=timezone.now(),
        )
        # Bob participates in the thread (default ``_make_event`` user). Seed
        # him as a real PostHog user with team access so the user-resolution
        # gate passes for happy-path tests; the silent-drop test deliberately
        # uses a different unknown user id.
        self.bob = User.objects.create(email="bob@example.com", distinct_id="user-2")
        OrganizationMembership.objects.create(organization=self.organization, user=self.bob)
        SlackUserProfileCache.objects.create(
            integration=self.integration,
            slack_user_id="U_BOB",
            email="bob@example.com",
            display_name="Bob",
            real_name="Bob Example",
            refreshed_at=timezone.now(),
        )

        self.task = self.Task.objects.create(
            team=self.team,
            title="Fix the broken dashboard export",
            description="desc",
            origin_product=self.Task.OriginProduct.SLACK,
            created_by=self.user,
            repository="org/repo",
        )
        self.task_run = self.TaskRun.objects.create(
            task=self.task,
            team=self.team,
            status=self.TaskRun.Status.IN_PROGRESS,
        )
        self.mapping = SlackThreadTaskMapping.objects.create(
            team=self.team,
            integration=self.integration,
            slack_workspace_id="T_SLACK",
            channel="C001",
            thread_ts="1000.0000",
            task=self.task,
            task_run=self.task_run,
            mentioning_slack_user_id="U_ALICE",
        )

        # Follow-ups are off until the thread creator turns them on, so every
        # routing test that expects a dispatch needs Alice opted in. The
        # mode-specific tests below overwrite this row.
        self.creator_settings = SlackSettings.objects.create(
            slack_workspace_id="T_SLACK",
            slack_user_id="U_ALICE",
            untagged_followup_mode=UntaggedFollowupMode.AUTO,
        )

    # --- Helpers -----------------------------------------------------------

    def _make_event(self, **overrides) -> dict:
        defaults = {
            "type": "message",
            "channel": "C001",
            "user": "U_BOB",
            "ts": "1001.0000",
            "thread_ts": "1000.0000",
            "text": "Could you also check the export filter logic, please",
        }
        defaults.update(overrides)
        return defaults

    def _make_question_event(self, **overrides) -> dict:
        defaults = {
            "channel": "C002",
            "channel_type": "channel",
            "ts": "2000.0000",
            "thread_ts": None,
            "text": "How many people signed up last week in PostHog?",
        }
        return self._make_event(**{**defaults, **overrides})

    def _route(
        self,
        event: dict,
        slack_team_id: str = "T_SLACK",
        *,
        is_ext_shared_channel: bool = False,
        replayed: bool = False,
    ) -> str:
        from products.slack_app.backend.api import route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        return route_posthog_code_event_to_relevant_region(
            request, event, slack_team_id, is_ext_shared_channel=is_ext_shared_channel, replayed=replayed
        )

    # --- Cheap pre-DB gates ------------------------------------------------

    def test_top_level_message_dropped_before_db(self):
        """A message with no ``thread_ts`` (or where ``thread_ts == ts``) is a
        top-level post in the channel, not a thread reply. One that fails the cheap
        question gates is dropped before touching the DB, because channel chatter
        dominates wire volume."""
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        event = self._make_event(thread_ts="1001.0000")  # same as ts
        with (
            patch("products.slack_app.backend.api.SlackThreadTaskMapping.objects.filter") as mock_filter,
            patch("products.slack_app.backend.api._start_mention_workflow") as mock_start,
        ):
            result = self._route(event)
        assert result == ROUTE_HANDLED_LOCALLY
        mock_filter.assert_not_called()
        mock_start.assert_not_called()

    @parameterized.expand(
        [
            ("an untagged question", {}, None, False, True),
            ("a private channel", {"channel_type": "group"}, None, False, True),
            (
                "a request without a question word",
                {"text": "need signups by country from PostHog for last month"},
                None,
                False,
                True,
            ),
            (
                "a question that does not name PostHog",
                {"text": "How many people signed up last week?"},
                None,
                False,
                True,
            ),
            ("a question to a person", {"text": "<@U_ALICE> how many signups last week?"}, None, False, False),
            ("a question that tags the app", {"text": "<@U0BOT> how many signups last week?"}, None, False, False),
            ("a group DM", {"channel_type": "mpim"}, None, False, False),
            ("the author picks up only tagged messages", {}, UntaggedFollowupMode.NEVER, False, False),
            ("the workspace picks up only tagged messages", {}, None, False, False, UntaggedFollowupMode.NEVER),
            (
                "the workspace picks up only tagged messages in a channel that answers automatically",
                {},
                None,
                False,
                True,
                UntaggedFollowupMode.NEVER,
                UntaggedFollowupMode.AUTO,
            ),
            (
                "the author picks up only tagged messages in a channel that answers automatically",
                {},
                UntaggedFollowupMode.NEVER,
                False,
                True,
                None,
                UntaggedFollowupMode.AUTO,
            ),
            (
                "the author picks up only tagged messages in a channel that asks first",
                {},
                UntaggedFollowupMode.NEVER,
                False,
                True,
                None,
                UntaggedFollowupMode.ASK,
            ),
            (
                "the author answers automatically in a channel that only answers mentions",
                {},
                UntaggedFollowupMode.AUTO,
                False,
                False,
                None,
                UntaggedFollowupMode.NEVER,
            ),
            ("an author without a PostHog account", {"user": "U_UNKNOWN"}, None, False, False),
            ("an externally shared channel", {}, None, True, False),
        ]
    )
    def test_top_level_question_starts_the_untagged_question_workflow(
        self, _name, overrides, author_mode, ext_shared, expect_dispatch, workspace_mode=None, channel_mode=None
    ):
        if author_mode is not None:
            SlackSettings.objects.create(
                slack_workspace_id="T_SLACK", slack_user_id="U_BOB", untagged_question_mode=author_mode
            )
        if workspace_mode is not None:
            SlackSettings.objects.create(
                slack_workspace_id="T_SLACK", slack_user_id=None, untagged_question_mode=workspace_mode
            )
        if channel_mode is not None:
            SlackChannelSettings.objects.create(
                slack_workspace_id="T_SLACK",
                slack_channel_id="C002",
                organization=self.organization,
                untagged_question_mode=channel_mode,
            )
        event = self._make_question_event(**overrides)
        with (
            patch(
                "products.slack_app.backend.services.channel_settings.is_slack_app_web_settings_enabled",
                return_value=True,
            ),
            patch("products.slack_app.backend.api.get_cached_bot_user_id", return_value="U0BOT"),
            patch("products.slack_app.backend.api._start_mention_workflow") as mock_start,
            patch("products.slack_app.backend.api._post_user_resolution_failure_reply") as mock_failure_reply,
        ):
            self._route(event, is_ext_shared_channel=ext_shared)

        assert mock_start.called is expect_dispatch
        # Nobody asked, so a drop says nothing, an unknown author included.
        mock_failure_reply.assert_not_called()
        if expect_dispatch:
            kwargs = mock_start.call_args.kwargs
            assert kwargs["untagged_question"] is True
            assert kwargs["posthog_user"].id == self.bob.id
            assert mock_start.call_args.args[1].id == self.integration.id

    @parameterized.expand(
        [
            ("the other region holds the workspace", True, True),
            ("nobody confirms it", None, False),
        ]
    )
    def test_top_level_question_for_a_workspace_held_elsewhere_crosses_only_when_claimed(
        self, _name, claimed, expect_proxy
    ):
        event = self._make_question_event()
        with (
            patch("products.slack_app.backend.api.cross_region_routing_enabled", return_value=True),
            patch("products.slack_app.backend.api.emit_slack_message_event", return_value=False),
            patch("products.slack_app.backend.api._mirror_message_event_to_other_region"),
            patch("products.slack_app.backend.api.does_other_region_claim_workspace", return_value=claimed),
            patch("products.slack_app.backend.api._proxy_event_and_return_route", return_value="proxied") as proxy,
            patch("products.slack_app.backend.api._start_mention_workflow") as mock_start,
        ):
            self._route(event, slack_team_id="T_ELSEWHERE")

        assert proxy.called is expect_proxy
        mock_start.assert_not_called()

    def test_no_user_dropped(self):
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        event = self._make_event(user=None)
        with patch("products.slack_app.backend.api._start_mention_workflow") as mock_start:
            result = self._route(event)
        assert result == ROUTE_HANDLED_LOCALLY
        mock_start.assert_not_called()

    def test_bot_author_dropped(self):
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        event = self._make_event(bot_id="B_OTHER")
        with patch("products.slack_app.backend.api._start_mention_workflow") as mock_start:
            result = self._route(event)
        assert result == ROUTE_HANDLED_LOCALLY
        mock_start.assert_not_called()

    def test_edited_message_dropped(self):
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        event = self._make_event(subtype="message_changed")
        with patch("products.slack_app.backend.api._start_mention_workflow") as mock_start:
            result = self._route(event)
        assert result == ROUTE_HANDLED_LOCALLY
        mock_start.assert_not_called()

    # --- Workflow trigger region hand-off ----------------------------------

    @parameterized.expand(
        [
            # The claims probe runs inside the queued task, so the webhook queues a mirror for
            # every locally-owned top-level post and the task decides whether it leaves the region.
            ("owned here", "T_SLACK", None, False, False, True, True),
            ("owned by the other region", "T_OTHER_REGION", None, False, True, False, False),
            # Nothing to trigger on, so no reason to queue a task looking for a region that wants it.
            ("an edit, owned by the other region", "T_OTHER_REGION", "message_changed", False, False, False, False),
            ("an edit, owned here", "T_SLACK", "message_changed", False, False, False, False),
            # The first attempt of a replay already emitted and queued the mirror, but the hand-off still holds.
            ("a replay, owned here", "T_SLACK", None, True, False, False, False),
            ("a replay, owned by the other region", "T_OTHER_REGION", None, True, True, False, False),
        ]
    )
    def test_top_level_post_reaches_every_region_holding_the_workspace(
        self, _name, slack_team_id, subtype, replayed, expect_full_proxy, expect_mirror_dispatch, expect_emit
    ):
        from products.slack_app.backend.api import (
            EMIT_ONLY_MIRROR_HEADER,
            REGION_PROXY_HEADER,
            ROUTE_HANDLED_LOCALLY,
            ROUTE_PROXIED,
        )

        # thread_ts == ts, so a top-level post
        event = self._make_event(thread_ts="1001.0000")
        if isinstance(subtype, str):
            event["subtype"] = subtype
        with (
            patch("products.slack_app.backend.api.cross_region_routing_enabled", return_value=True),
            patch("products.slack_app.backend.api._proxy_event_to_region") as mock_proxy,
            patch("products.slack_app.backend.tasks.mirror_slack_message_event.delay") as mock_delay,
            patch("products.slack_app.backend.slack_workflow_events.produce_internal_event") as mock_produce,
        ):
            result = self._route(event, slack_team_id=slack_team_id, replayed=replayed)

        assert result == (ROUTE_PROXIED if expect_full_proxy else ROUTE_HANDLED_LOCALLY)
        assert mock_proxy.called is expect_full_proxy
        assert mock_delay.called is expect_mirror_dispatch
        assert mock_produce.called is expect_emit
        if expect_mirror_dispatch:
            kwargs = mock_delay.call_args.kwargs
            assert kwargs["headers"][EMIT_ONLY_MIRROR_HEADER] == "1"
            # Without the proxy marker the receiver would treat the mirror as a fresh Slack
            # delivery and hop it back, so its absence is a routing-loop regression.
            assert kwargs["headers"][REGION_PROXY_HEADER] == "1"
            assert "eu.posthog.com" in kwargs["target_url"]

    def test_emit_only_mirror_emits_for_local_projects_and_nothing_else(self):
        from products.slack_app.backend.api import (
            EMIT_ONLY_MIRROR_HEADER,
            REGION_PROXY_HEADER,
            ROUTE_HANDLED_LOCALLY,
            route_posthog_code_event_to_relevant_region,
        )

        event = self._make_event(thread_ts="1001.0000")
        request = self.factory.post(
            "/slack/event-callback/",
            HTTP_HOST="us.posthog.com",
            headers={REGION_PROXY_HEADER: "1", EMIT_ONLY_MIRROR_HEADER: "1"},
        )
        with (
            patch("products.slack_app.backend.api.cross_region_routing_enabled", return_value=True),
            patch("products.slack_app.backend.api._proxy_event_to_region") as mock_proxy,
            patch("products.slack_app.backend.slack_workflow_events.produce_internal_event") as mock_produce,
            patch("products.slack_app.backend.api._start_mention_workflow") as mock_start,
        ):
            result = route_posthog_code_event_to_relevant_region(request, event, "T_SLACK")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_produce.assert_called_once()
        assert mock_produce.call_args.args[0] == self.team.id
        mock_proxy.assert_not_called()
        mock_start.assert_not_called()

    def test_owned_thread_stays_local_without_an_emit_only_mirror(self):
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        event = self._make_event()  # thread_ts != ts, a reply
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="eu.posthog.com")
        with (
            patch("products.slack_app.backend.api.cross_region_routing_enabled", return_value=True),
            patch("products.slack_app.backend.api.does_other_region_claim_workspace", return_value=True),
            patch("products.slack_app.backend.api._proxy_event_to_region") as mock_proxy,
            patch(
                "products.slack_app.backend.api._start_mention_workflow", return_value=ROUTE_HANDLED_LOCALLY
            ) as start,
            patch("products.slack_app.backend.tasks.mirror_slack_message_event.delay") as mock_delay,
            patch("products.slack_app.backend.slack_workflow_events.produce_internal_event"),
        ):
            result = route_posthog_code_event_to_relevant_region(request, event, "T_SLACK")

        assert result == ROUTE_HANDLED_LOCALLY
        mock_proxy.assert_not_called()
        start.assert_called_once()
        mock_delay.assert_not_called()

    @parameterized.expand(
        [
            ("a post a product takes", {}, "slack", True, True, False),
            ("a post no product takes", {}, "slack", False, True, True),
            # The other region holds other projects, so its handlers see the post that its mirror carries.
            ("a post the other region mirrored", {}, "mirror", True, True, False),
            ("a thread reply", {"thread_ts": "1999.0000"}, "slack", True, False, False),
            ("a bot post", {"bot_id": "B_OTHER"}, "slack", True, False, False),
            ("an edit", {"subtype": "message_changed"}, "slack", True, False, False),
            ("an externally shared channel", {}, "shared", True, False, False),
            # A post that tags the app is a command, which the ``app_mention`` copy runs.
            (
                "a post that tags the app",
                {"text": "<@U0BOT> stamp https://github.com/org/repo/pull/7"},
                "slack",
                True,
                False,
                False,
            ),
        ]
    )
    def test_a_channel_message_handler_that_takes_a_post_keeps_it_from_the_agent(
        self, _name, overrides, delivery, takes, expect_offer, expect_question
    ):
        from products.slack_app.backend.api import (
            EMIT_ONLY_MIRROR_HEADER,
            REGION_PROXY_HEADER,
            route_posthog_code_event_to_relevant_region,
        )

        offered: list[tuple[str, str, str, tuple[int, ...]]] = []

        def handler(message):
            offered.append((message.channel_id, message.message_ts, message.slack_user_id, message.poster_user_ids()))
            return takes

        overrides = dict(overrides)
        text = overrides.pop(
            "text", "How many people signed up last week in PostHog? https://github.com/org/repo/pull/7"
        )
        event = self._make_question_event(text=text, **overrides)
        headers = {REGION_PROXY_HEADER: "1", EMIT_ONLY_MIRROR_HEADER: "1"} if delivery == "mirror" else {}
        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com", headers=headers)
        with (
            patch.dict("posthog.slack.channel_messages._handlers", {"test": handler}, clear=True),
            patch("products.slack_app.backend.api.get_cached_bot_user_id", return_value="U0BOT"),
            patch("products.slack_app.backend.slack_workflow_events.produce_internal_event"),
            patch("products.slack_app.backend.api._start_mention_workflow") as mock_start,
        ):
            route_posthog_code_event_to_relevant_region(
                request, event, "T_SLACK", is_ext_shared_channel=delivery == "shared"
            )

        assert offered == ([("C002", "2000.0000", "U_BOB", (self.bob.id,))] if expect_offer else [])
        assert mock_start.called is expect_question

    # --- Mapping + FF gate -------------------------------------------------

    def test_thread_without_mapping_dropped(self):
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        self.mapping.delete()
        with (
            patch("products.slack_app.backend.api.resolve_user_for_workspace") as mock_resolve,
            patch("products.slack_app.backend.api._start_mention_workflow") as mock_start,
        ):
            result = self._route(self._make_event())
        assert result == ROUTE_HANDLED_LOCALLY
        mock_resolve.assert_not_called()
        mock_start.assert_not_called()

    # --- Cross-org access gate -------------------------------------------

    def test_user_without_access_to_mapping_team_dropped_silently(self):
        """A workspace can be connected to multiple orgs; the message author
        may belong to a different org than the one that owns the thread's
        mapping. The handler must drop silently rather than dispatch a
        workflow against an integration the user has no access to."""
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        other_org = Organization.objects.create(name="Other Org")
        other_team = Team.objects.create(organization=other_org, name="Other Team")
        carol = User.objects.create(email="carol@example.com", distinct_id="user-3")
        OrganizationMembership.objects.create(organization=other_org, user=carol)
        # Carol's only org is "Other Org" — she has no access to ``self.team``,
        # which owns the mapping. The same Slack workspace is wired to both.
        Integration.objects.create(
            team=other_team,
            kind="slack",
            integration_id="T_SLACK",
            config={"scope": self.integration.config["scope"]},
            sensitive_config={"access_token": "xoxb-other"},
        )
        SlackUserProfileCache.objects.create(
            integration=self.integration,
            slack_user_id="U_CAROL",
            email="carol@example.com",
            display_name="Carol",
            real_name="Carol Example",
            refreshed_at=timezone.now(),
        )

        with patch("products.slack_app.backend.api._start_mention_workflow") as mock_start:
            result = self._route(self._make_event(user="U_CAROL"))
        assert result == ROUTE_HANDLED_LOCALLY
        mock_start.assert_not_called()

    # --- User-resolution gate ---------------------------------------------

    def test_unknown_user_dropped_silently(self):
        """An untagged thread message from a Slack user we can't resolve drops
        silently — unlike the mention path, no failure reply is posted, because
        per-observer notices would spam the thread on every message."""
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        event = self._make_event(user="U_UNKNOWN")
        with (
            patch("products.slack_app.backend.api._post_user_resolution_failure_reply") as mock_failure,
            patch("products.slack_app.backend.api._start_mention_workflow") as mock_start,
            patch("products.slack_app.backend.api.posthoganalytics.capture") as mock_capture,
        ):
            result = self._route(event)
        assert result == ROUTE_HANDLED_LOCALLY
        mock_failure.assert_not_called()
        mock_start.assert_not_called()
        assert mock_capture.call_args.kwargs["properties"]["slack_email_available"] is False

    # --- Scope + approval gates ------------------------------------------

    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_missing_scopes_dropped_silently(self):
        """Scopes can only be missing if they were revoked after the mapping
        was created. Drop silently rather than reposting the notice on every
        message."""
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        with (
            patch(
                "products.slack_app.backend.api.SlackIntegration.missing_scopes", return_value=frozenset({"chat:write"})
            ),
            patch("products.slack_app.backend.api.notify_missing_scopes") as mock_notify,
            patch("products.slack_app.backend.api._start_mention_workflow") as mock_start,
        ):
            result = self._route(self._make_event())
        assert result == ROUTE_HANDLED_LOCALLY
        mock_notify.assert_not_called()
        mock_start.assert_not_called()

    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_unapproved_ext_shared_channel_dropped_silently(self):
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, route_posthog_code_event_to_relevant_region

        request = self.factory.post("/slack/event-callback/", HTTP_HOST="us.posthog.com")
        with (
            patch(
                "products.slack_app.backend.api.shared_channel_access",
                return_value=SharedChannelAccess.NEEDS_APPROVAL,
            ),
            patch("products.slack_app.backend.api._post_channel_approval_prompt") as mock_prompt,
            patch("products.slack_app.backend.api._start_mention_workflow") as mock_start,
        ):
            result = route_posthog_code_event_to_relevant_region(
                request, self._make_event(), "T_SLACK", is_ext_shared_channel=True
            )
        assert result == ROUTE_HANDLED_LOCALLY
        mock_prompt.assert_not_called()
        mock_start.assert_not_called()

    # --- Rules command not invoked for untagged --------------------------

    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_rules_command_text_does_not_trigger_command_redirect(self):
        """A rules-shaped message in an untagged thread (no @mention) must not be read as a
        command — the user never addressed us, so they are owed no pointer at the slash
        command. It should flow through to the regular mention workflow with
        ``untagged_followup=True`` so the classifier in the workflow can drop
        it as off-topic."""
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        rules_text = '@PostHog rules add "use the helper" org/repo'
        with (
            patch("products.slack_app.backend.api._redirect_mention_command") as mock_redirect,
            patch(
                "products.slack_app.backend.api._start_mention_workflow", return_value=ROUTE_HANDLED_LOCALLY
            ) as mock_start,
        ):
            result = self._route(self._make_event(text=rules_text))
        assert result == ROUTE_HANDLED_LOCALLY
        mock_redirect.assert_not_called()
        mock_start.assert_called_once()
        assert mock_start.call_args.kwargs["untagged_followup"] is True

    # --- Workflow handoff (happy path) -----------------------------------

    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_tagged_message_starts_workflow_with_resolved_user_and_untagged_flag(self):
        """Happy path: the handler runs the same gates as a mention but on
        success starts the workflow with ``untagged_followup=True`` and the
        resolved PostHog user. The classifier and thread-history fetch happen
        inside the workflow."""
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        with patch(
            "products.slack_app.backend.api._start_mention_workflow", return_value=ROUTE_HANDLED_LOCALLY
        ) as mock_start:
            result = self._route(self._make_event(user="U_ALICE"))
        assert result == ROUTE_HANDLED_LOCALLY
        mock_start.assert_called_once()
        kwargs = mock_start.call_args.kwargs
        assert kwargs["posthog_user"].id == self.user.id
        assert kwargs["untagged_followup"] is True

    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_file_only_reply_reaches_mention_workflow(self):
        """A file-only thread reply has empty text and the ``file_share`` subtype —
        both gates must admit it or attachments silently never reach the agent."""
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        event = self._make_event(
            user="U_ALICE",
            text="",
            subtype="file_share",
            files=[{"id": "F123", "name": "debug.log"}],
        )
        with patch(
            "products.slack_app.backend.api._start_mention_workflow", return_value=ROUTE_HANDLED_LOCALLY
        ) as mock_start:
            result = self._route(event)
        assert result == ROUTE_HANDLED_LOCALLY
        mock_start.assert_called_once()
        assert mock_start.call_args.kwargs["untagged_followup"] is True

    # --- Thread creator's follow-up mode ----------------------------------

    def _set_creator_mode(self, mode: str | None) -> None:
        self.creator_settings.untagged_followup_mode = mode
        self.creator_settings.save(update_fields=["untagged_followup_mode"])

    @parameterized.expand(
        [
            ("auto_other_person", UntaggedFollowupMode.AUTO, "U_BOB", True),
            # `ask` still dispatches here: the prompt is raised inside the workflow,
            # once the classifier has judged the reply worth forwarding.
            ("ask_other_person", UntaggedFollowupMode.ASK, "U_BOB", True),
            ("ask_creator", UntaggedFollowupMode.ASK, "U_ALICE", True),
            ("never_other_person", UntaggedFollowupMode.NEVER, "U_BOB", False),
            # `never` means nobody, the creator included.
            ("never_creator", UntaggedFollowupMode.NEVER, "U_ALICE", False),
            ("unset", None, "U_BOB", True),
        ]
    )
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_webhook_dispatches_unless_the_creator_switched_followups_off(self, _name, mode, author, expect_workflow):
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        self._set_creator_mode(mode)
        with patch(
            "products.slack_app.backend.api._start_mention_workflow", return_value=ROUTE_HANDLED_LOCALLY
        ) as mock_start:
            result = self._route(self._make_event(user=author))
        assert result == ROUTE_HANDLED_LOCALLY
        assert mock_start.called is expect_workflow
        if expect_workflow:
            assert mock_start.call_args.kwargs["untagged_followup"] is True

    # --- Symmetry with the app_mention path -------------------------------

    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_app_mention_and_tagged_message_both_reach_mention_workflow(self):
        """Both event types end at ``_start_mention_workflow`` with the user
        resolved; only the ``untagged_followup`` kwarg differs."""
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        mention_event = {
            "type": "app_mention",
            "channel": "C001",
            "user": "U_ALICE",
            "ts": "1000.0000",
            "thread_ts": "1000.0000",
            "text": "<@BOT> please fix the export",
        }
        followup_event = self._make_event(user="U_ALICE")
        with patch(
            "products.slack_app.backend.api._start_mention_workflow", return_value=ROUTE_HANDLED_LOCALLY
        ) as mock_start:
            self._route(mention_event)
            self._route(followup_event)
        assert mock_start.call_count == 2
        first, second = mock_start.call_args_list
        assert first.kwargs.get("untagged_followup", False) is False
        assert first.kwargs["posthog_user"].id == self.user.id
        assert second.kwargs["untagged_followup"] is True
        assert second.kwargs["posthog_user"].id == self.user.id

    @parameterized.expand(
        [
            ("bot_id_resolved", "U0BOT", "<@U0BOT> another one using opus 5", False),
            ("bot_id_unresolvable", None, "<@U0BOT> another one using opus 5", True),
            ("path_mention", "U0BOT", "<@U0BOT>/posthog-js still fails", True),
        ]
    )
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_tagged_reply_skips_untagged_followup_path(self, _name, bot_user_id, text, expect_workflow):
        """Slack delivers a tagged thread reply as both ``app_mention`` and
        ``message``, under different event ids. The ``message`` copy must not
        enter the untagged-followup pipeline — otherwise the classifier and the
        ``ask`` prompt run on a message that explicitly addressed the app. If
        the bot user id can't be resolved the gate fails open and the reply
        dispatches as before. A mention glued to a ``/`` is a package path, not
        a tag — its ``app_mention`` copy is dropped as ``path_mention``, so the
        ``message`` copy must keep flowing or the reply reaches nothing."""
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY

        event = self._make_event(text=text)
        with (
            patch("products.slack_app.backend.api.get_cached_bot_user_id", return_value=bot_user_id),
            patch(
                "products.slack_app.backend.api._start_mention_workflow", return_value=ROUTE_HANDLED_LOCALLY
            ) as mock_start,
        ):
            result = self._route(event)
        assert result == ROUTE_HANDLED_LOCALLY
        assert mock_start.called is expect_workflow
        if expect_workflow:
            assert mock_start.call_args.kwargs["untagged_followup"] is True

    # --- Edits that add the tag --------------------------------------------

    @parameterized.expand(
        [
            ("never_seen_before_the_edit", None, 20, {}, False, None),
            ("reply_dropped_with_followups_off", "untagged_reply_followups_off", 20, {}, False, None),
            ("original_mention_already_handled", "mention", 20, {}, False, "handled_as_mention"),
            ("untagged_reply_already_dispatched", "untagged_reply", 20, {}, False, "handled_as_untagged_followup"),
            ("second_edit_of_the_same_message", "edited_mention", 20, {}, False, "handled_as_edited_mention"),
            ("replay_of_an_edit_whose_route_failed", "edited_mention", 20, {}, True, None),
            ("posted_before_the_window", None, 2 * 60 * 60, {}, False, "too_old"),
            ("message_changed_envelope", None, 20, {"subtype": "message_changed"}, False, "message_changed_envelope"),
        ]
    )
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_edited_mention_runs_only_when_the_message_was_never_handled(
        self, _name, earlier, posted_seconds_ago, edit_overrides, replayed, expected_ignore_cause
    ):
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, SLACK_MENTION_DROPPED_EVENT

        now = time.time()
        untagged_reply = self._make_event(user="U_ALICE", ts=f"{now - posted_seconds_ago:.6f}")
        mention = {**untagged_reply, "type": "app_mention", "text": "<@U0BOT> check the export filter logic"}
        edited_mention = {**mention, "edited": {"user": "U_ALICE", "ts": f"{now:.6f}"}, **edit_overrides}
        earlier_events = {
            "untagged_reply": untagged_reply,
            "untagged_reply_followups_off": untagged_reply,
            "mention": mention,
            "edited_mention": edited_mention,
        }
        if earlier == "untagged_reply_followups_off":
            self._set_creator_mode(UntaggedFollowupMode.NEVER)

        with (
            patch(
                "products.slack_app.backend.api._start_mention_workflow", return_value=ROUTE_HANDLED_LOCALLY
            ) as mock_start,
            patch("products.slack_app.backend.api.posthoganalytics.capture") as mock_capture,
        ):
            if earlier is not None:
                self._route(earlier_events[earlier])
            mock_start.reset_mock()
            mock_capture.reset_mock()
            result = self._route(edited_mention, replayed=replayed)

        assert result == ROUTE_HANDLED_LOCALLY
        assert mock_start.called is (expected_ignore_cause is None)
        if expected_ignore_cause is None:
            assert mock_start.call_args.kwargs.get("untagged_followup", False) is False
        else:
            drops = [
                call.kwargs["properties"]
                for call in mock_capture.call_args_list
                if call.kwargs["event"] == SLACK_MENTION_DROPPED_EVENT
            ]
            assert [(drop["drop_reason"], drop.get("edit_ignore_cause")) for drop in drops] == [
                ("ignored:edit", expected_ignore_cause)
            ]

    # --- Reply to a bare mention -------------------------------------------

    @parameterized.expand(
        [
            ("same_person", "U_BOB", 30, "and how many signups last week", False, True, []),
            ("no_bare_mention_in_the_thread", None, 30, "and how many signups last week", False, False, []),
            (
                "another_person",
                "U_ALICE",
                30,
                "and how many signups last week",
                False,
                False,
                ["awaited_reply_other_user"],
            ),
            (
                "another_person_but_the_thread_has_a_run",
                "U_ALICE",
                30,
                "and how many signups last week",
                True,
                True,
                [],
            ),
            ("tagged_copy", "U_BOB", 30, "<@U0BOT> how many signups last week", False, False, []),
            (
                "thread_older_than_a_claim_can_live",
                "U_BOB",
                2 * 60 * 60,
                "and how many signups last week",
                False,
                False,
                [],
            ),
        ]
    )
    @override_settings(DEBUG=False, CLOUD_DEPLOYMENT="US")
    def test_untagged_reply_runs_only_when_the_thread_awaits_its_author(
        self, _name, awaited_from, thread_age_seconds, text, thread_has_run, expect_workflow, expected_drop_reasons
    ):
        from products.slack_app.backend.api import ROUTE_HANDLED_LOCALLY, SLACK_MENTION_DROPPED_EVENT
        from products.slack_app.backend.services.bare_mention import await_request

        now = time.time()
        thread_ts = f"{now - thread_age_seconds:.6f}"
        if awaited_from is not None:
            await_request("T_SLACK", "C001", thread_ts, slack_user_id=awaited_from)
        if thread_has_run:
            self.mapping.thread_ts = thread_ts
            self.mapping.save(update_fields=["thread_ts"])
        event = self._make_event(user="U_BOB", thread_ts=thread_ts, ts=f"{now:.6f}", text=text)

        with (
            patch("products.slack_app.backend.api.does_other_region_claim_workspace", return_value=False),
            patch("products.slack_app.backend.api.get_cached_bot_user_id", return_value="U0BOT"),
            patch(
                "products.slack_app.backend.api._start_mention_workflow", return_value=ROUTE_HANDLED_LOCALLY
            ) as mock_start,
            patch("products.slack_app.backend.api.posthoganalytics.capture") as mock_capture,
        ):
            result = self._route(event)

        assert result == ROUTE_HANDLED_LOCALLY
        assert mock_start.called is expect_workflow
        if expect_workflow:
            assert mock_start.call_args.kwargs["untagged_followup"] is thread_has_run
            assert mock_start.call_args.kwargs["awaited_request_reply"] is not thread_has_run
        drop_reasons = [
            call.kwargs["properties"]["drop_reason"]
            for call in mock_capture.call_args_list
            if call.kwargs["event"] == SLACK_MENTION_DROPPED_EVENT
        ]
        assert drop_reasons == expected_drop_reasons


class TestMirrorSlackMessageEventTask(SimpleTestCase):
    """The queued mirror task owns the claims probe, so the webhook-side tests above cannot
    cover it: only the task decides whether a mirror actually leaves the region."""

    @parameterized.expand(
        [
            ("other region claims the workspace", True, True),
            ("other region does not claim it", False, False),
            # An unknown answer must not turn into cross-region traffic for every message.
            ("claims probe failed", None, False),
        ]
    )
    def test_sends_only_when_the_other_region_claims_the_workspace(self, _name, claimed, expect_sent):
        from products.slack_app.backend.tasks import mirror_slack_message_event

        with (
            patch(
                "products.slack_app.backend.tasks.does_other_region_claim_workspace",
                return_value=claimed,
            ),
            patch("products.slack_app.backend.tasks.send_region_proxy_request") as mock_send,
        ):
            mirror_slack_message_event(
                slack_team_id="T_SLACK",
                incoming_host="eu.posthog.com",
                target_url="https://us.posthog.com/slack/event-callback/",
                headers={"X-PostHog-Region-Proxied": "1", "X-PostHog-Slack-Emit-Only": "1"},
                body='{"type": "event_callback"}',
            )

        assert mock_send.called is expect_sent
        if expect_sent:
            kwargs = mock_send.call_args.kwargs
            assert kwargs["target_url"] == "https://us.posthog.com/slack/event-callback/"
            assert kwargs["headers"]["X-PostHog-Slack-Emit-Only"] == "1"
            assert kwargs["body"] == b'{"type": "event_callback"}'
