import re

# Run ids read {team_id}_{level}_{YYYYMMDD}_{HHMMSS}[_{job_id}][_{run_label}], and every manual admin run sets a label.
MANUAL_RUN_LABEL = "manual"
_UNLABELLED_RUN_ID = re.compile(r"\d+_[a-z]+_\d{8}_\d{6}(?:_(?P<job_id>[^_]+))?")


def is_manual_run(run_id: str | None, job_id: str | None) -> bool:
    """Whether a person started the run rather than the schedule. A manual run can reuse a job's id with its own
    parameters, so it is never the job's scheduled run."""
    match = _UNLABELLED_RUN_ID.fullmatch(run_id or "")
    return match is None or match["job_id"] != (job_id or None)
