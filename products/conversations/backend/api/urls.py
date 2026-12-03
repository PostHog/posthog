"""URL configuration for Conversations widget and external API."""

from django.urls import path, re_path

from posthog.ip_restrictions import ip_restrictions_exempt

from .email_events import (
    email_capture_handler,
    email_inbound_handler,
    email_outbound_handler,
    email_sender_status_handler,
)
from .email_settings import (
    EmailConfirmForwardingView,
    EmailConnectView,
    EmailDisconnectView,
    EmailSendTestView,
    EmailSetDefaultView,
    EmailSetDisplayNameView,
    EmailSetSenderNameTemplateView,
    EmailSetTrustedRelayView,
    EmailStatusView,
    EmailVerifyDomainView,
    EmailVerifyForwardingView,
)
from .external import ExternalTicketView
from .github_setup import (
    GithubConnectView,
    GithubCreateIssueView,
    GithubDisconnectView,
    GithubReposView,
    GithubSelectReposView,
    GithubStatusView,
)
from .restore import WidgetRestoreRedeemView, WidgetRestoreRequestView
from .slack_channels import SlackChannelsView
from .slack_events import supporthog_event_handler
from .slack_interactivity import supporthog_interactivity_handler
from .slack_oauth import SupportSlackAuthorizeView, SupportSlackDisconnectView, support_slack_oauth_callback
from .teams_channels import TeamsChannelsView, TeamsInstallAppView, TeamsSelectChannelView, TeamsTeamsView
from .teams_events import teams_event_handler
from .teams_oauth import TeamsAuthorizeView, TeamsDisconnectView, teams_oauth_callback
from .widget import WidgetMarkReadView, WidgetMessagesView, WidgetMessageView, WidgetTicketsView
from .widget_attachments import WidgetAttachmentView

urlpatterns = [
    path("v1/widget/message", ip_restrictions_exempt(WidgetMessageView.as_view()), name="widget-message-v1"),
    path(
        "v1/widget/messages/<uuid:ticket_id>",
        ip_restrictions_exempt(WidgetMessagesView.as_view()),
        name="widget-messages-v1",
    ),
    path(
        "v1/widget/messages/<uuid:ticket_id>/read",
        ip_restrictions_exempt(WidgetMarkReadView.as_view()),
        name="widget-mark-read-v1",
    ),
    path(
        "v1/widget/attachments",
        ip_restrictions_exempt(WidgetAttachmentView.as_view()),
        name="widget-attachments-v1",
    ),
    path("v1/widget/tickets", ip_restrictions_exempt(WidgetTicketsView.as_view()), name="widget-tickets-v1"),
    path(
        "v1/widget/restore/request",
        ip_restrictions_exempt(WidgetRestoreRequestView.as_view()),
        name="widget-restore-request-v1",
    ),
    path("v1/widget/restore", ip_restrictions_exempt(WidgetRestoreRedeemView.as_view()), name="widget-restore-v1"),
    # SupportHog Slack app
    re_path(r"^v1/slack/events/?$", supporthog_event_handler, name="supporthog-slack-events"),
    re_path(
        r"^v1/slack/interactivity/?$",
        supporthog_interactivity_handler,
        name="supporthog-slack-interactivity",
    ),
    re_path(r"^v1/slack/authorize/?$", SupportSlackAuthorizeView.as_view(), name="supporthog-slack-authorize"),
    re_path(r"^v1/slack/callback/?$", support_slack_oauth_callback, name="supporthog-slack-callback"),
    re_path(r"^v1/slack/disconnect/?$", SupportSlackDisconnectView.as_view(), name="supporthog-slack-disconnect"),
    re_path(r"^v1/slack/channels/?$", SlackChannelsView.as_view(), name="slack-channels"),
    # SupportHog Teams app
    re_path(r"^v1/teams/events/?$", teams_event_handler, name="supporthog-teams-events"),
    re_path(r"^v1/teams/authorize/?$", TeamsAuthorizeView.as_view(), name="supporthog-teams-authorize"),
    re_path(r"^v1/teams/callback/?$", teams_oauth_callback, name="supporthog-teams-callback"),
    re_path(r"^v1/teams/disconnect/?$", TeamsDisconnectView.as_view(), name="supporthog-teams-disconnect"),
    re_path(r"^v1/teams/teams/?$", TeamsTeamsView.as_view(), name="teams-teams"),
    re_path(r"^v1/teams/channels/?$", TeamsChannelsView.as_view(), name="teams-channels"),
    re_path(r"^v1/teams/install/?$", TeamsInstallAppView.as_view(), name="teams-install"),
    re_path(r"^v1/teams/select-channel/?$", TeamsSelectChannelView.as_view(), name="teams-select-channel"),
    # Email channel
    re_path(r"^v1/email/capture/?$", email_capture_handler, name="email-capture"),
    re_path(r"^v1/email/inbound/?$", email_inbound_handler, name="email-inbound"),
    re_path(r"^v1/email/outbound/?$", email_outbound_handler, name="email-outbound"),
    re_path(r"^v1/email/sender-status/?$", email_sender_status_handler, name="email-sender-status"),
    re_path(r"^v1/email/status/?$", EmailStatusView.as_view(), name="email-status"),
    re_path(r"^v1/email/connect/?$", EmailConnectView.as_view(), name="email-connect"),
    re_path(
        r"^v1/email/confirm-forwarding/?$",
        EmailConfirmForwardingView.as_view(),
        name="email-confirm-forwarding",
    ),
    re_path(
        r"^v1/email/verify-forwarding/?$",
        EmailVerifyForwardingView.as_view(),
        name="email-verify-forwarding",
    ),
    re_path(r"^v1/email/disconnect/?$", EmailDisconnectView.as_view(), name="email-disconnect"),
    re_path(r"^v1/email/set-default/?$", EmailSetDefaultView.as_view(), name="email-set-default"),
    re_path(r"^v1/email/set_display_name/?$", EmailSetDisplayNameView.as_view(), name="email-set-display-name"),
    re_path(
        r"^v1/email/set_sender_name_template/?$",
        EmailSetSenderNameTemplateView.as_view(),
        name="email-set-sender-name-template",
    ),
    re_path(r"^v1/email/set-trusted-relay/?$", EmailSetTrustedRelayView.as_view(), name="email-set-trusted-relay"),
    re_path(r"^v1/email/verify-domain/?$", EmailVerifyDomainView.as_view(), name="email-verify-domain"),
    re_path(r"^v1/email/send-test/?$", EmailSendTestView.as_view(), name="email-send-test"),
    # GitHub Issues channel
    re_path(r"^v1/github/status/?$", GithubStatusView.as_view(), name="github-status"),
    re_path(r"^v1/github/connect/?$", GithubConnectView.as_view(), name="github-connect"),
    re_path(r"^v1/github/disconnect/?$", GithubDisconnectView.as_view(), name="github-disconnect"),
    re_path(r"^v1/github/repos/?$", GithubReposView.as_view(), name="github-repos"),
    re_path(r"^v1/github/select-repos/?$", GithubSelectReposView.as_view(), name="github-select-repos"),
    re_path(r"^v1/github/create-issue/?$", GithubCreateIssueView.as_view(), name="github-create-issue"),
    path(
        "external/ticket/<uuid:ticket_id>", ip_restrictions_exempt(ExternalTicketView.as_view()), name="external-ticket"
    ),
]
