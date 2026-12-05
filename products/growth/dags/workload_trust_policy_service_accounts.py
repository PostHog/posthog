import dagster
import pydantic

from posthog.dags.common import JobOwners
from posthog.workload_identity.service_account_backfill import backfill_policy_service_accounts


class WorkloadTrustPolicyServiceAccountsConfig(dagster.Config):
    dry_run: bool = pydantic.Field(
        default=True,
        description="Only log the service account each policy would get. Turn off to create them and link the policies.",
    )
    team_ids: list[int] = pydantic.Field(
        default_factory=list,
        description="Limit the run to these projects. Empty runs every policy that has no service account.",
    )


@dagster.op
def backfill_workload_trust_policy_service_accounts_op(
    context: dagster.OpExecutionContext, config: WorkloadTrustPolicyServiceAccountsConfig
) -> None:
    result = backfill_policy_service_accounts(dry_run=config.dry_run, team_ids=config.team_ids, log=context.log.info)

    context.add_output_metadata(
        {
            "dry_run": dagster.MetadataValue.bool(config.dry_run),
            "linked": dagster.MetadataValue.int(len(result.linked)),
            "granted_project_access": dagster.MetadataValue.int(len(result.granted_project_access)),
            "failed": dagster.MetadataValue.int(len(result.failed)),
        }
    )
    if result.failed:
        raise dagster.Failure(
            description=f"{len(result.failed)} policies could not be linked to a service account.",
            metadata={"failed": dagster.MetadataValue.json(dict(result.failed))},
        )


@dagster.job(
    description="Creates a service account for each workload trust policy that has none, and links it, so the "
    "policy's tokens act as that account instead of the organization owner. Manual-run only; dry run by default.",
    tags={"owner": JobOwners.TEAM_GROWTH.value},
)
def backfill_workload_trust_policy_service_accounts_job() -> None:
    backfill_workload_trust_policy_service_accounts_op()
