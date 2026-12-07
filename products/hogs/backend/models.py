import uuid
from datetime import UTC, datetime, timedelta

from django.conf import settings
from django.db import models
from django.utils import timezone

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import uuid7

from products.hogs.backend.topic_domain.needs import sync_needs


def goal_check_slot(now: datetime, created_at: datetime) -> datetime:
    today = now.astimezone(UTC).replace(
        hour=created_at.astimezone(UTC).hour,
        minute=0,
        second=0,
        microsecond=0,
    )
    return today + timedelta(days=1) if now >= today + timedelta(hours=1) else today


class Topic(TeamScopedRootMixin):
    id = models.UUIDField(primary_key=True, default=uuid7, editable=False)
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+", db_constraint=False)
    title = models.CharField(max_length=255)
    mission = models.TextField()
    # Version of the Signals projection last announced to replicas. Signals owns the scout and report rows.
    scout_digest = models.CharField(max_length=64, null=True)
    chat_model = models.CharField(max_length=255, blank=True)
    chat_effort = models.CharField(max_length=32, blank=True, default="", db_default="")
    chat_billing = models.CharField(max_length=32, blank=True, default="", db_default="")
    state = models.JSONField(default=dict)
    revision = models.PositiveBigIntegerField(default=1)
    archived = models.BooleanField(default=False)
    deleted = models.BooleanField(default=False)
    conversation_id = models.UUIDField(null=True, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    next_goal_check_at = models.DateTimeField(null=True, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]

    def save(self, *args, **kwargs) -> None:
        fields = kwargs.get("update_fields")
        if fields is None or "state" in fields:
            sync_needs(self.state, timezone.now())
        if fields is None or {"state", "archived", "deleted", "scout_digest"} & set(fields):
            eligible = not (self.archived or self.deleted) and (
                self.state.get("topic", {}).get("goals")
                or "scout_registry" in self.state
                or self.scout_digest is not None
            )
            previous = self.next_goal_check_at
            if not eligible:
                self.next_goal_check_at = None
            elif previous is None:
                now = timezone.now()
                self.next_goal_check_at = goal_check_slot(now, self.created_at or now)
            if fields is not None and self.next_goal_check_at != previous:
                kwargs["update_fields"] = {*fields, "next_goal_check_at"}
        super().save(*args, **kwargs)

    def save_and_publish(
        self, *, command_id: uuid.UUID | None = None, fingerprint: str | None = None, state_changed: bool = True
    ) -> None:
        self.revision += 1
        self.save(update_fields=["state", "revision"] if state_changed else ["revision"])
        CommandReceipt.objects.for_team(self.team_id).create(
            team_id=self.team_id,
            topic=self,
            command_id=command_id or uuid.uuid4(),
            revision=self.revision,
            fingerprint=fingerprint,
        )

    def save_internal_state(self) -> None:
        self.save(update_fields=["state"])


class CommandReceipt(TeamScopedRootMixin):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    all_teams = models.Manager()
    topic = models.ForeignKey(Topic, on_delete=models.CASCADE, related_name="receipts")
    command_id = models.UUIDField()
    revision = models.PositiveBigIntegerField()
    fingerprint = models.CharField(max_length=64, null=True)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [models.UniqueConstraint(fields=["topic", "command_id"], name="hogs_unique_topic_command")]


class ChatTurn(TeamScopedRootMixin):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    all_teams = models.Manager()
    topic = models.ForeignKey(Topic, on_delete=models.CASCADE, related_name="turns")
    message_id = models.UUIDField()
    text = models.TextField()
    run_id = models.UUIDField(db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    finished_at = models.DateTimeField(null=True)
    target_message_id = models.UUIDField(null=True)

    class Meta:
        default_manager_name = "all_teams"
        ordering = ["id"]
        constraints = [models.UniqueConstraint(fields=["topic", "message_id"], name="hogs_unique_topic_message")]


class FileRevision(TeamScopedRootMixin):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    all_teams = models.Manager()
    topic = models.ForeignKey(Topic, on_delete=models.CASCADE, related_name="files")
    path = models.TextField()
    revision = models.PositiveBigIntegerField()
    operation = models.UUIDField()
    base = models.PositiveBigIntegerField(null=True)
    competing_with = models.PositiveBigIntegerField(null=True)
    contents = models.BinaryField()

    class Meta:
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(fields=["topic", "path", "revision"], name="hogs_unique_file_revision"),
            models.UniqueConstraint(fields=["topic", "path", "operation"], name="hogs_unique_file_operation"),
        ]


class BoardRun(TeamScopedRootMixin):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    all_teams = models.Manager()
    topic = models.ForeignKey(Topic, on_delete=models.CASCADE, related_name="board_runs")
    item_id = models.UUIDField()
    task_id = models.UUIDField()
    run_id = models.UUIDField(unique=True)
    finished = models.BooleanField(default=False)
    cancel_requested_at = models.DateTimeField(null=True)
    parent_turn = models.ForeignKey(ChatTurn, on_delete=models.SET_NULL, null=True, related_name="children")
    request_id = models.UUIDField(null=True)
    notified = models.BooleanField(default=False, db_default=False)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(fields=["topic", "request_id"], name="hogs_unique_child_request"),
            models.UniqueConstraint(
                fields=["topic", "item_id"], condition=models.Q(finished=False), name="hogs_one_live_board_run"
            ),
        ]


class ChildWait(TeamScopedRootMixin):
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, related_name="+", db_constraint=False)
    all_teams = models.Manager()
    topic = models.ForeignKey(Topic, on_delete=models.CASCADE, related_name="child_waits")
    turn = models.ForeignKey(ChatTurn, on_delete=models.CASCADE, related_name="child_waits")
    request_id = models.UUIDField()
    parent_run_id = models.UUIDField()
    item_ids = models.JSONField(default=list)
    child_run_ids = models.JSONField(default=list)
    status = models.CharField(max_length=16, default="waiting")

    class Meta:
        default_manager_name = "all_teams"
        constraints = [models.UniqueConstraint(fields=["topic", "request_id"], name="hogs_unique_child_wait")]
