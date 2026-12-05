from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel


class SignalSpace(TeamScopedRootMixin, UUIDModel):
    """One area of a customer's product that Self-driving looks after, attached to a collection.

    A collection is a top-level folder of the file system. The space has no name of its own: its name
    is the folder's name, so the Library and Self-driving can never disagree about it.

    Reports and scouts are linked to a space through `SignalSpaceReport` and `SignalScoutConfig.space`.
    They are not filed in the folder, because the file system holds one place per item, deletes the
    objects inside a deleted folder, and would be flooded by the volume of reports.
    """

    MAX_DESCRIPTION_LENGTH = 2000

    # See SignalScoutConfig.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    # The folder row is referenced by id, never by path. A rename rewrites every path under the
    # folder, and only the row id survives it.
    # There is no database constraint, so a raw delete of the folder row, which skips Django's
    # cascade, leaves the space row behind instead of failing at commit. Read spaces through
    # `live`, which drops a space whose folder row is gone.
    collection = models.OneToOneField(
        "posthog.FileSystem", on_delete=models.CASCADE, db_constraint=False, related_name="+"
    )
    description = models.TextField(blank=True, default="")
    # The context document. SET_NULL so that a deleted notebook leaves a space without context,
    # and the next write can create a new one.
    context_notebook = models.ForeignKey(
        "notebooks.Notebook", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "all_teams"
        verbose_name = "Signal space"
        verbose_name_plural = "Signal spaces"

    @classmethod
    def live_q(cls, prefix: str = "") -> models.Q:
        """The condition for a live space: its collection's row exists and is a top-level folder.

        A collection moved under another folder hides its space without deleting it, so moving
        the folder back brings the space back. `prefix` is the lookup path from the queried model
        to the space, such as `space__`.
        """
        return models.Q(**{f"{prefix}collection__type": "folder", f"{prefix}collection__depth": 1})

    @classmethod
    def live(cls, team_id: int) -> models.QuerySet["SignalSpace"]:
        """The team's live spaces, each with its collection's row loaded."""
        return cls.objects.for_team(team_id).filter(cls.live_q()).select_related("collection")


class SignalSpaceGoal(TeamScopedRootMixin, UUIDModel):
    """What a space is trying to achieve: a sentence, and optionally the saved insight that shows it."""

    MAX_PER_SPACE = 10
    MAX_TEXT_LENGTH = 500

    # See SignalScoutConfig.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    space = models.ForeignKey(SignalSpace, on_delete=models.CASCADE, related_name="goals")
    text = models.TextField()
    insight = models.ForeignKey(
        "product_analytics.Insight", on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    position = models.IntegerField(default=0)
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "all_teams"
        ordering = ["position", "created_at", "id"]
        verbose_name = "Signal space goal"
        verbose_name_plural = "Signal space goals"


class SignalSpaceReport(TeamScopedRootMixin, UUIDModel):
    """A report's membership of a space. A report can be in several spaces."""

    class Source(models.TextChoices):
        SCOUT = "scout", "Scout"
        PERSON = "person", "Person"
        AGENT = "agent", "Agent"
        # Carried over from a report that merged into this one, or from the report this one recurs.
        MERGE = "merge", "Merge"

    # See SignalScoutConfig.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    # The unique constraint below leads with `space`, so its index serves the lookups by space.
    space = models.ForeignKey(SignalSpace, on_delete=models.CASCADE, db_index=False, related_name="report_links")
    report = models.ForeignKey("signals.SignalReport", on_delete=models.CASCADE, related_name="space_links")
    source = models.CharField(max_length=16, choices=Source.choices)
    added_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(fields=["space", "report"], name="signal_space_report_unique"),
        ]
        verbose_name = "Signal space report"
        verbose_name_plural = "Signal space reports"


class SignalSpaceSpec(TeamScopedRootMixin, UUIDModel):
    """A customer-maintained spec in a space. The body is a notebook, and this row holds its state.

    A spec is not a `SignalReport`. A report filed by a person passes the safety judge, emits signals,
    counts against daily limits and can be merged or closed by the pipeline. A spec that the customer
    maintains must be subject to none of that.
    """

    class State(models.TextChoices):
        PROPOSED = "proposed", "Proposed"
        DRAFT = "draft", "Draft"
        READY = "ready", "Ready"
        BUILDING = "building", "Building"
        DONE = "done", "Done"
        DISMISSED = "dismissed", "Dismissed"

    MAX_EVIDENCE = 50
    MAX_TITLE_LENGTH = 200

    # See SignalScoutConfig.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    space = models.ForeignKey(SignalSpace, on_delete=models.CASCADE, related_name="specs")
    notebook = models.OneToOneField("notebooks.Notebook", on_delete=models.CASCADE, related_name="+")
    state = models.CharField(max_length=16, choices=State.choices, default=State.DRAFT)
    owner = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    # The scout's skill name when a scout proposed the spec. Null when a person wrote it.
    proposed_by_scout = models.CharField(max_length=200, null=True, blank=True)
    created_by = models.ForeignKey(
        "posthog.User", on_delete=models.SET_NULL, null=True, blank=True, db_constraint=False, related_name="+"
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        default_manager_name = "all_teams"
        verbose_name = "Signal space spec"
        verbose_name_plural = "Signal space specs"


class SignalSpaceSpecEvidence(TeamScopedRootMixin, UUIDModel):
    """A report that a spec cites as evidence."""

    # See SignalScoutConfig.all_teams for rationale.
    all_teams = models.Manager()  # noqa: DJ012

    team = models.ForeignKey(
        "posthog.Team", on_delete=models.CASCADE, db_constraint=False, db_index=False, related_name="+"
    )
    # The unique constraint below leads with `spec`, so its index serves the lookups by spec.
    spec = models.ForeignKey(SignalSpaceSpec, on_delete=models.CASCADE, db_index=False, related_name="evidence")
    report = models.ForeignKey("signals.SignalReport", on_delete=models.CASCADE, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        default_manager_name = "all_teams"
        constraints = [
            models.UniqueConstraint(fields=["spec", "report"], name="signal_space_spec_evidence_unique"),
        ]
        verbose_name = "Signal space spec evidence"
        verbose_name_plural = "Signal space spec evidence"
