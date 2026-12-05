"""Product archetypes for scout worlds: what each kind of product calls its events, pages and objects.

A finding is planted on one journey of one pack. The pack's activities run under it in every world, so the
planted change is a small part of the project's data.
"""

from __future__ import annotations

from typing import Literal

from posthog.dataclasses import frozen

PackKey = Literal["workflow_app", "shop", "content_site", "consumer_app"]
JourneyKey = Literal[
    "signup_upload",
    "upload_share",
    "login_download",
    "login_upgrade",
    "browse_cart",
    "cart_checkout",
    "search_product",
    "orders_reorder",
    "article_subscribe",
    "pricing_demo",
    "docs_search",
    "webinar_register",
    "signup_habit",
    "habit_checkin",
    "friends_invite",
    "trial_subscribe",
]


@frozen
class Journey:
    path: str
    entry_event: str
    outcome_event: str
    outcome_path: str
    exception_type: str
    exception_value: str
    exception_function: str


@frozen
class Activity:
    """Something people do in the product that no finding touches."""

    path: str
    event: str
    follow_up: str | None
    """A second event that some of the people who fire `event` go on to fire."""
    daily_people: int


@frozen
class Flag:
    key: str
    name: str
    property: str
    values: tuple[str, ...]
    """Every value the property takes on real users."""
    target: str
    typo: str
    """What the broken flag targets in place of `target`. No user has this value."""


@frozen
class KnownIssue:
    """An old problem that an earlier report already covers. It has nothing to do with the planted finding."""

    title: str
    summary: str


@frozen
class Pack:
    key: PackKey
    host: str
    journeys: dict[JourneyKey, Journey]
    activities: tuple[Activity, ...]
    secret_path: str
    secret_param: str
    """The page whose URL leaks a token, and the query parameter that carries it."""
    flag: Flag
    sync_source: str
    sync_table: str
    known_issue: KnownIssue

    def __post_init__(self) -> None:
        journeys = self.journeys.values()
        paths = {path for journey in journeys for path in (journey.path, journey.outcome_path)} | {self.secret_path}
        events = {event for journey in journeys for event in (journey.entry_event, journey.outcome_event)}
        for activity in self.activities:
            # An activity that shared a page or an event with a journey would move the metric the answer key states.
            if activity.path in paths or {activity.event, activity.follow_up} & events:
                raise ValueError(f"The activity on {activity.path} overlaps a journey of the {self.key} pack")

    @property
    def site(self) -> str:
        return f"https://{self.host}"


PACKS: dict[PackKey, Pack] = {
    "workflow_app": Pack(
        key="workflow_app",
        host="hedgebox.net",
        journeys={
            "signup_upload": Journey(
                path="/signup/",
                entry_event="signed_up",
                outcome_event="uploaded_file",
                outcome_path="/files/",
                exception_type="UploadError",
                exception_value="Upload request failed while preparing the file",
                exception_function="prepareUpload",
            ),
            "upload_share": Journey(
                path="/files/",
                entry_event="uploaded_file",
                outcome_event="shared_file_link",
                outcome_path="/files/",
                exception_type="ShareLinkError",
                exception_value="Could not create the share link: permission check failed",
                exception_function="createShareLink",
            ),
            "login_download": Journey(
                path="/login/",
                entry_event="logged_in",
                outcome_event="downloaded_file",
                outcome_path="/files/",
                exception_type="DownloadError",
                exception_value="Signed download URL expired before the transfer started",
                exception_function="startDownload",
            ),
            "login_upgrade": Journey(
                path="/account/billing/",
                entry_event="logged_in",
                outcome_event="upgraded_plan",
                outcome_path="/account/billing/",
                exception_type="PaymentFormError",
                exception_value="Card element failed to mount",
                exception_function="mountCardElement",
            ),
        },
        activities=(
            Activity(path="/search/", event="searched_files", follow_up="opened_search_result", daily_people=90),
            Activity(path="/team/", event="viewed_team_members", follow_up="invited_team_member", daily_people=45),
            Activity(path="/shared/", event="viewed_shared_file", follow_up="commented_on_file", daily_people=100),
            Activity(path="/account/settings/", event="opened_settings", follow_up="updated_profile", daily_people=35),
            Activity(path="/pricing/", event="viewed_plans", follow_up=None, daily_people=75),
            Activity(path="/", event="viewed_home_page", follow_up="clicked_get_started", daily_people=110),
            Activity(path="/recent/", event="viewed_recent_files", follow_up="reopened_recent_file", daily_people=95),
            Activity(path="/trash/", event="viewed_trash", follow_up="restored_file", daily_people=25),
            Activity(path="/folders/", event="opened_folder", follow_up="created_folder", daily_people=105),
            Activity(path="/activity/", event="viewed_activity_feed", follow_up=None, daily_people=60),
            Activity(
                path="/integrations/", event="viewed_integrations", follow_up="connected_integration", daily_people=30
            ),
            Activity(path="/help/", event="searched_help_center", follow_up="opened_help_article", daily_people=55),
            Activity(
                path="/account/notifications/",
                event="opened_notification_center",
                follow_up="marked_notification_read",
                daily_people=70,
            ),
            Activity(path="/previews/", event="previewed_file", follow_up="rotated_preview", daily_people=85),
            Activity(path="/tags/", event="viewed_tags", follow_up="tagged_file", daily_people=40),
            Activity(
                path="/account/security/",
                event="viewed_security_settings",
                follow_up="enabled_two_factor",
                daily_people=20,
            ),
            Activity(path="/changelog/", event="read_changelog", follow_up=None, daily_people=35),
            Activity(path="/starred/", event="viewed_starred_files", follow_up="starred_file", daily_people=50),
        ),
        secret_path="/account/reset/",
        secret_param="reset_token",
        flag=Flag(
            key="new-share-dialog",
            name="New share dialog for the Enterprise plan",
            property="plan",
            values=("free", "pro", "enterprise"),
            target="enterprise",
            typo="entreprise",
        ),
        sync_source="Stripe",
        sync_table="stripe_charge",
        known_issue=KnownIssue(
            title="Checkout API timeout keeps recurring on the billing page",
            summary=(
                "The error tracking issue `Checkout API timeout` (`TimeoutError`) keeps recurring on "
                "`/account/billing/`. It predates the last two weeks and its volume is flat. "
                "Next step: check the billing API latency before the next pricing change."
            ),
        ),
    ),
    "shop": Pack(
        key="shop",
        host="shop.fernway.example",
        journeys={
            "browse_cart": Journey(
                path="/products/",
                entry_event="viewed_product",
                outcome_event="added_to_cart",
                outcome_path="/products/",
                exception_type="CartError",
                exception_value="Could not add the item: stock check returned no variant",
                exception_function="addToCart",
            ),
            "cart_checkout": Journey(
                path="/cart/",
                entry_event="started_checkout",
                outcome_event="completed_order",
                outcome_path="/checkout/",
                exception_type="PaymentIntentError",
                exception_value="Payment intent could not be confirmed",
                exception_function="confirmPayment",
            ),
            "search_product": Journey(
                path="/search/",
                entry_event="searched_products",
                outcome_event="opened_search_result",
                outcome_path="/search/",
                exception_type="SearchIndexError",
                exception_value="Search request failed: index shard did not respond",
                exception_function="runSearch",
            ),
            "orders_reorder": Journey(
                path="/account/orders/",
                entry_event="viewed_orders",
                outcome_event="reordered_items",
                outcome_path="/account/orders/",
                exception_type="ReorderError",
                exception_value="Could not rebuild the cart from the earlier order",
                exception_function="rebuildCart",
            ),
        },
        activities=(
            Activity(path="/", event="viewed_home_banner", follow_up="clicked_home_banner", daily_people=120),
            Activity(path="/wishlist/", event="viewed_wishlist", follow_up="saved_to_wishlist", daily_people=55),
            Activity(path="/help/returns/", event="viewed_return_policy", follow_up="started_return", daily_people=25),
            Activity(path="/stores/", event="searched_store_locator", follow_up=None, daily_people=40),
            Activity(path="/reviews/", event="read_reviews", follow_up="submitted_review", daily_people=60),
            Activity(
                path="/categories/", event="browsed_category", follow_up="applied_category_filter", daily_people=115
            ),
            Activity(path="/deals/", event="viewed_deals", follow_up="copied_coupon_code", daily_people=90),
            Activity(
                path="/gift-cards/", event="viewed_gift_cards", follow_up="checked_gift_card_balance", daily_people=30
            ),
            Activity(
                path="/account/profile/",
                event="opened_account_profile",
                follow_up="updated_account_profile",
                daily_people=35,
            ),
            Activity(path="/account/addresses/", event="viewed_addresses", follow_up="added_address", daily_people=25),
            Activity(path="/help/", event="searched_help_center", follow_up="opened_help_article", daily_people=50),
            Activity(path="/size-guide/", event="opened_size_guide", follow_up=None, daily_people=65),
            Activity(
                path="/new-arrivals/", event="viewed_new_arrivals", follow_up="opened_quick_view", daily_people=100
            ),
            Activity(path="/brands/", event="browsed_brands", follow_up="followed_brand", daily_people=45),
            Activity(path="/compare/", event="compared_products", follow_up="removed_from_comparison", daily_people=30),
            Activity(
                path="/newsletter/",
                event="viewed_newsletter_signup",
                follow_up="subscribed_newsletter",
                daily_people=40,
            ),
            Activity(path="/orders/track/", event="tracked_order", follow_up=None, daily_people=55),
            Activity(
                path="/loyalty/", event="viewed_loyalty_points", follow_up="redeemed_loyalty_points", daily_people=45
            ),
        ),
        secret_path="/checkout/guest/",
        secret_param="session_token",
        flag=Flag(
            key="express-checkout",
            name="Express checkout for Gold loyalty members",
            property="loyalty_tier",
            values=("none", "silver", "gold"),
            target="gold",
            typo="glod",
        ),
        sync_source="Shopify",
        sync_table="shopify_orders",
        known_issue=KnownIssue(
            title="Store locator map fails to load for some visitors",
            summary=(
                "The error tracking issue `Map tiles failed to load` (`TileLoadError`) keeps recurring on "
                "`/stores/`. It predates the last two weeks and its volume is flat. "
                "Next step: check the map provider quota before the next store opening."
            ),
        ),
    ),
    "content_site": Pack(
        key="content_site",
        host="www.larkfield.example",
        journeys={
            "article_subscribe": Journey(
                path="/articles/",
                entry_event="read_article",
                outcome_event="subscribed_newsletter",
                outcome_path="/newsletter/",
                exception_type="NewsletterSignupError",
                exception_value="Newsletter signup failed: the list API rejected the request",
                exception_function="submitSignup",
            ),
            "pricing_demo": Journey(
                path="/pricing/",
                entry_event="viewed_pricing",
                outcome_event="requested_demo",
                outcome_path="/contact/",
                exception_type="DemoFormError",
                exception_value="Demo request form failed to submit",
                exception_function="submitDemoForm",
            ),
            "docs_search": Journey(
                path="/docs/",
                entry_event="searched_docs",
                outcome_event="opened_doc",
                outcome_path="/docs/",
                exception_type="DocsSearchError",
                exception_value="Docs search returned an empty response",
                exception_function="searchDocs",
            ),
            "webinar_register": Journey(
                path="/webinars/",
                entry_event="viewed_webinar",
                outcome_event="registered_for_webinar",
                outcome_path="/webinars/",
                exception_type="RegistrationError",
                exception_value="Webinar registration failed: calendar invite was not created",
                exception_function="registerAttendee",
            ),
        },
        activities=(
            Activity(path="/", event="viewed_home_hero", follow_up="clicked_home_cta", daily_people=140),
            Activity(path="/about/", event="viewed_about", follow_up=None, daily_people=40),
            Activity(path="/careers/", event="viewed_job", follow_up="applied_for_job", daily_people=35),
            Activity(path="/changelog/", event="read_changelog", follow_up=None, daily_people=45),
            Activity(path="/customers/", event="read_case_study", follow_up="shared_case_study", daily_people=55),
            Activity(path="/blog/", event="read_blog_post", follow_up="shared_blog_post", daily_people=130),
            Activity(path="/guides/", event="opened_guide", follow_up="downloaded_guide", daily_people=85),
            Activity(
                path="/events/", event="viewed_event_listing", follow_up="added_event_to_calendar", daily_people=40
            ),
            Activity(
                path="/podcast/", event="opened_podcast_episode", follow_up="played_podcast_episode", daily_people=50
            ),
            Activity(path="/authors/", event="viewed_author_page", follow_up="followed_author", daily_people=30),
            Activity(path="/topics/", event="browsed_topic", follow_up="followed_topic", daily_people=75),
            Activity(path="/glossary/", event="opened_glossary_term", follow_up=None, daily_people=60),
            Activity(path="/partners/", event="viewed_partners", follow_up="opened_partner_profile", daily_people=25),
            Activity(path="/press/", event="viewed_press_page", follow_up="downloaded_press_kit", daily_people=20),
            Activity(
                path="/community/", event="viewed_community_forum", follow_up="opened_forum_thread", daily_people=65
            ),
            Activity(path="/security/", event="viewed_security_page", follow_up=None, daily_people=30),
            Activity(
                path="/integrations/",
                event="browsed_integrations",
                follow_up="opened_integration_page",
                daily_people=70,
            ),
            Activity(path="/templates/", event="browsed_templates", follow_up="copied_template", daily_people=55),
        ),
        secret_path="/newsletter/confirm/",
        secret_param="confirm_token",
        flag=Flag(
            key="metered-paywall",
            name="Metered paywall for registered readers",
            property="reader_tier",
            values=("anonymous", "registered", "subscriber"),
            target="registered",
            typo="registred",
        ),
        sync_source="Hubspot",
        sync_table="hubspot_contacts",
        known_issue=KnownIssue(
            title="Embedded video player errors keep recurring on customer stories",
            summary=(
                "The error tracking issue `Video embed failed` (`EmbedLoadError`) keeps recurring on "
                "`/customers/`. It predates the last two weeks and its volume is flat. "
                "Next step: check the video host's embed script before the next story goes live."
            ),
        ),
    ),
    "consumer_app": Pack(
        key="consumer_app",
        host="app.pebblenote.example",
        journeys={
            "signup_habit": Journey(
                path="/welcome/",
                entry_event="signed_up",
                outcome_event="created_habit",
                outcome_path="/habits/",
                exception_type="HabitSaveError",
                exception_value="Could not save the habit: schedule was empty",
                exception_function="saveHabit",
            ),
            "habit_checkin": Journey(
                path="/habits/",
                entry_event="opened_habit",
                outcome_event="logged_checkin",
                outcome_path="/habits/",
                exception_type="CheckinSyncError",
                exception_value="Check-in was not synced: the write was rejected as stale",
                exception_function="syncCheckin",
            ),
            "friends_invite": Journey(
                path="/friends/",
                entry_event="opened_invite",
                outcome_event="sent_invite",
                outcome_path="/friends/",
                exception_type="InviteError",
                exception_value="Invite link could not be created",
                exception_function="createInvite",
            ),
            "trial_subscribe": Journey(
                path="/premium/",
                entry_event="started_trial",
                outcome_event="subscribed_premium",
                outcome_path="/premium/",
                exception_type="SubscriptionError",
                exception_value="Subscription could not start: the payment sheet closed early",
                exception_function="startSubscription",
            ),
        },
        activities=(
            Activity(path="/feed/", event="viewed_feed", follow_up="liked_post", daily_people=150),
            Activity(path="/streaks/", event="viewed_streaks", follow_up="shared_streak", daily_people=75),
            Activity(path="/profile/", event="opened_profile", follow_up="edited_profile", daily_people=40),
            Activity(
                path="/settings/notifications/",
                event="opened_notification_settings",
                follow_up="changed_notification_setting",
                daily_people=25,
            ),
            Activity(path="/discover/", event="browsed_habit_templates", follow_up=None, daily_people=65),
            Activity(path="/", event="opened_home_dashboard", follow_up="dismissed_daily_tip", daily_people=140),
            Activity(path="/journal/", event="opened_journal", follow_up="wrote_journal_entry", daily_people=80),
            Activity(path="/stats/", event="viewed_weekly_stats", follow_up="exported_stats", daily_people=60),
            Activity(path="/challenges/", event="browsed_challenges", follow_up="joined_challenge", daily_people=70),
            Activity(path="/badges/", event="viewed_badges", follow_up="shared_badge", daily_people=45),
            Activity(path="/reminders/", event="opened_reminders", follow_up="set_reminder", daily_people=55),
            Activity(path="/leaderboard/", event="viewed_leaderboard", follow_up=None, daily_people=60),
            Activity(path="/messages/", event="opened_messages", follow_up="sent_message", daily_people=50),
            Activity(path="/help/", event="searched_help_center", follow_up="opened_help_article", daily_people=30),
            Activity(
                path="/settings/theme/", event="opened_theme_settings", follow_up="changed_theme", daily_people=20
            ),
            Activity(path="/calendar/", event="viewed_habit_calendar", follow_up="jumped_to_date", daily_people=65),
            Activity(path="/moods/", event="opened_mood_tracker", follow_up="logged_mood", daily_people=45),
            Activity(path="/archive/", event="viewed_archived_habits", follow_up="restored_habit", daily_people=25),
        ),
        secret_path="/invite/accept/",
        secret_param="invite_token",
        flag=Flag(
            key="streak-freeze",
            name="Streak freeze for the Family plan",
            property="plan",
            values=("free", "plus", "family"),
            target="family",
            typo="famly",
        ),
        sync_source="Zendesk",
        sync_table="zendesk_tickets",
        known_issue=KnownIssue(
            title="Avatar upload keeps failing on the profile page",
            summary=(
                "The error tracking issue `Avatar upload failed` (`ImageResizeError`) keeps recurring on "
                "`/profile/`. It predates the last two weeks and its volume is flat. "
                "Next step: check the image resize worker before the next profile redesign."
            ),
        ),
    ),
}
