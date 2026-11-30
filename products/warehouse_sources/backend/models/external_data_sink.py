from django.db import models

from posthog.models.scoping.root_mixin import TeamScopedRootMixin
from posthog.models.utils import UUIDModel, sane_repr


class ExternalDataSink(TeamScopedRootMixin, UUIDModel):
    """One place a schema's rows go: a destination, in the shape its role names.

    The PostHog warehouse is a sink too, through the team's `PostHogWarehouse` destination row.
    """

    class Role(models.TextChoices):
        # The table as the source has it.
        PRIMARY = "primary", "Primary"
        # Every version of each row.
        SCD2 = "scd2", "SCD2"

    # `db_constraint=False`: a real FK constraint to the hot `posthog_team` table would take a
    # lock on it while being created.
    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    # No index of its own because the unique constraint below leads with `schema`.
    schema = models.ForeignKey(
        "warehouse_sources.ExternalDataSchema", on_delete=models.CASCADE, db_index=False, related_name="+"
    )
    destination = models.ForeignKey(
        "warehouse_sources.ExternalDataDestination", on_delete=models.CASCADE, related_name="+"
    )
    role = models.CharField(max_length=32, choices=Role, default=Role.PRIMARY.value)
    created_at = models.DateTimeField(auto_now_add=True)

    __repr__ = sane_repr("id", "schema_id", "destination_id", "role")

    class Meta:
        db_table = "posthog_externaldatasink"
        constraints = [
            models.UniqueConstraint(fields=["schema", "destination", "role"], name="wsd_sink_schema_dest_role_uq"),
        ]


class ExternalDataSinkRun(TeamScopedRootMixin, UUIDModel):
    """What happened to one sink in one sync run.

    Created when the run starts, so the sinks of a run cannot change while it runs. The job
    completes when every one of its sink runs has completed.
    """

    class Status(models.TextChoices):
        RUNNING = "running", "Running"
        COMPLETED = "completed", "Completed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Canceled"

    team = models.ForeignKey("posthog.Team", on_delete=models.CASCADE, db_constraint=False, related_name="+")
    # No index of its own because the unique constraint below leads with `job`.
    job = models.ForeignKey(
        "warehouse_sources.ExternalDataJob", on_delete=models.CASCADE, db_index=False, related_name="+"
    )
    sink = models.ForeignKey(ExternalDataSink, on_delete=models.CASCADE, related_name="+")
    status = models.CharField(max_length=32, choices=Status, default=Status.RUNNING.value)
    # Set once, from the job, when the job completes. A retried attempt resets the job's count, so
    # adding per sink as batches land would count the earlier attempt's rows too.
    rows_synced = models.BigIntegerField(null=True, blank=True)
    latest_error = models.TextField(null=True, blank=True)
    # The warehouse sink's post-load result, kept for whichever sink completes the job last.
    # `table_size_written` is null until that result is saved.
    queryable_folder = models.TextField(null=True, blank=True)
    table_size_written = models.BooleanField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    __repr__ = sane_repr("id", "job_id", "sink_id", "status", "rows_synced")

    class Meta:
        db_table = "posthog_externaldatasinkrun"
        constraints = [
            # Billing reads the sink runs of completed jobs by `job`, so including `team`,
            # `status` and `rows_synced` lets that read be an index-only scan.
            models.UniqueConstraint(
                fields=["job", "sink"],
                include=["team", "status", "rows_synced"],
                name="wsd_sink_run_job_sink_uniq",
            ),
        ]
