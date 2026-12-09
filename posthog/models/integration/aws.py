"""AWS role/credential-based integrations (S3, Redshift, Kinesis, S3-compatible endpoints)."""

import re
import json
from collections.abc import Mapping
from typing import Any, ClassVar, Literal

from django.conf import settings

import structlog
from rest_framework.exceptions import ValidationError

from posthog.credentials import AWSKeyPair
from posthog.credentials_service.callers import CredentialsCaller
from posthog.credentials_service.settings_fallback import get_or_settings
from posthog.dataclasses import frozen
from posthog.integrations.contracts import IntegrationConflict, IntegrationRecord
from posthog.models.user import User
from posthog.models.utils import UUIDT
from posthog.security.url_validation import is_url_allowed

from . import common, model, row_writes
from .postgres import RedshiftIntegration

_AWSKindType = Literal[
    model.Integration.IntegrationKind.AWS_KINESIS,
    model.Integration.IntegrationKind.AWS_REDSHIFT,
    model.Integration.IntegrationKind.AWS_S3,
    model.Integration.IntegrationKind.AWS_WAREHOUSE_SOURCES,
]

LOGGER = structlog.get_logger(__name__)


def _read_aws_credentials(integration: model.Integration) -> AWSKeyPair:
    try:
        # SAFETY: Safety is delegated to the integration which must guarantee
        # sensitive_config keys are correctly assigned.
        return AWSKeyPair.unsafe_from_strings(
            integration.sensitive_config["aws_access_key_id"], integration.sensitive_config["aws_secret_access_key"]
        )
    except KeyError as e:
        raise common.IntegrationError(f"Integration is not valid: {str(e)} missing")


def _create_unique_aws_integration(
    *,
    team_id: int,
    kind: _AWSKindType,
    name: str,
    account_id: str,
    credentials: AWSKeyPair,
    created_by: "User | None",
    **extra,
) -> IntegrationRecord:
    """Create an AWS integration from credentials and an account."""
    return _create_unique_named_integration(
        team_id=team_id,
        kind=kind,
        name=name,
        config={"name": name, "aws_account_id": account_id, **extra},
        sensitive_config={
            "aws_access_key_id": credentials.access_key_id,
            "aws_secret_access_key": credentials.secret_access_key,
        },
        created_by=created_by,
    )


class DuplicateNameError(common.IntegrationError):
    pass


def _create_unique_named_integration(
    *,
    team_id: int,
    kind: str,
    name: str,
    config: dict[str, str],
    sensitive_config: dict[str, str],
    created_by: "User | None",
) -> IntegrationRecord:
    """Create an integration, rejecting a name already taken for this team and kind.

    Unlike most integrations, `name` is a free-form user-supplied identifier rather than one derived
    from the external connection (an OAuth account id, service-account email, etc.). So we create
    rather than upsert and raise a 400 error, on conflicts.
    """
    try:
        # The SDK creates the row in a savepoint, so a conflict does not abort the surrounding transaction.
        return row_writes.creator_accessor(kind).create(
            team_id,
            external_id=name,
            config=config,
            sensitive_config=sensitive_config,
            created_by_id=created_by.id if created_by else None,
        )
    except IntegrationConflict:
        raise DuplicateNameError(f"An integration named '{name}' already exists")


def is_unique_aws_role_by_organization_id(aws_role_arn: str, organization_id: str) -> bool:
    """Check if the AWS role is only in one organization.

    This is used as a security measure to block multiple organizations from
    assuming the same role.

    In the future we may lift this restriction, but initially we want to make sure about
    AWS role ownership with this check. This complements other runtime checks in
    batch exports; see `get_credentials_using_user_aws_role` in
    `s3_batch_export.py`.
    """
    has_same_aws_role_integrations = (
        model.Integration.objects.select_related("team__organization")
        .filter(
            kind__in=(
                model.Integration.IntegrationKind.AWS_S3,
                model.Integration.IntegrationKind.AWS_REDSHIFT,
                model.Integration.IntegrationKind.AWS_KINESIS,
                model.Integration.IntegrationKind.AWS_WAREHOUSE_SOURCES,
            ),
            config__aws_role_arn=aws_role_arn,
        )
        .exclude(team__organization_id=organization_id)
    ).exists()

    if has_same_aws_role_integrations:
        return False

    return True


def _return_non_empty_str_from_config_for_aws(config: Mapping, key: str, friendly_name: str) -> str:
    return common._return_non_empty_str_from_config(config, key, friendly_name=friendly_name, kind="AWS")


AWS_ROLE_ARN_RE = re.compile(r"^arn:aws(-[a-z-]+)?:iam::\d{12}:role/.+")


def _assume_role_is_allowed(sts: Any, aws_role_arn: str, **kwargs: str) -> bool:
    """Whether STS lets us assume the role. Only an AccessDenied counts as a refusal."""
    from botocore.exceptions import (  # noqa: PLC0415 — keeps botocore off the module import path (startup time)
        BotoCoreError,
        ClientError,
    )

    try:
        sts.assume_role(RoleArn=aws_role_arn, RoleSessionName="PostHog-validate-aws-role-arn", **kwargs)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "AccessDenied":
            return False
        LOGGER.exception("Assume role probe failed")
        raise common.IntegrationError("Could not validate AWS role ARN due to an internal error. Try again later.")
    except BotoCoreError:
        # A timeout says nothing about the trust policy, so it must not pass as a refusal.
        LOGGER.exception("Assume role probe failed")
        raise common.IntegrationError("Could not validate AWS role ARN due to an internal error. Try again later.")
    return True


def validate_aws_role_arn(aws_role_arn: str, our_aws_role_arn: str, external_id: str) -> None:
    """Validate we can assume an AWS role ARN.

    Users who have configured role based authentication must grant one of our
    AWS roles permissions to assume their role. So, here we validate that
    our_aws_role_arn can assume their aws_role_arn.

    This requires two steps: A first step to assume our own AWS role (as the
    current session's role may not necessarilly be the one we have given our
    users), and a second step to actually test whether we can assume our user's
    role.
    """
    import boto3  # noqa: PLC0415 — keeps botocore off the module import path (startup time)
    from botocore.config import Config  # noqa: PLC0415
    from botocore.exceptions import BotoCoreError, ClientError  # noqa: PLC0415

    if not AWS_ROLE_ARN_RE.match(aws_role_arn):
        raise common.IntegrationError("AWS role ARN is not valid")

    if not our_aws_role_arn:
        raise common.IntegrationError(
            "Connecting with an IAM role is not available on this PostHog instance. Connect with access keys instead."
        )

    config = Config(connect_timeout=5, read_timeout=5, retries={"max_attempts": 1})
    sts = boto3.client("sts", config=config)
    try:
        first_response = sts.assume_role(
            RoleArn=our_aws_role_arn,
            RoleSessionName="PostHog-validate-aws-role-arn",
            Policy=json.dumps(
                # Narrow permissions to only allow assuming provided role with this
                # session.
                {
                    "Version": "2012-10-17",
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": ["sts:AssumeRole"],
                            "Resource": aws_role_arn,
                        },
                    ],
                }
            ),
        )
    except (ClientError, BotoCoreError):
        LOGGER.exception("Assume role failed")
        raise common.IntegrationError("Could not validate AWS role ARN due to an internal error. Try again later.")

    external_session = boto3.Session(
        aws_access_key_id=first_response["Credentials"]["AccessKeyId"],
        aws_secret_access_key=first_response["Credentials"]["SecretAccessKey"],
        aws_session_token=first_response["Credentials"]["SessionToken"],
    )
    external_sts = external_session.client("sts", config=config)

    # These two tests are required to test both that an external id is
    # required and that it's not set to wildcard.
    # Generated the way organization IDs are, so a wildcard that matches organization IDs also lets this one through.
    if _assume_role_is_allowed(external_sts, aws_role_arn, ExternalId=f"posthog-{UUIDT()}"):
        raise common.IntegrationError(
            f"The provided role '{aws_role_arn}' allows access without a required external id condition. Update the role's policy with a condition to match '{external_id}' as a external id."
        )

    if _assume_role_is_allowed(external_sts, aws_role_arn):
        raise common.IntegrationError(
            f"The provided role '{aws_role_arn}' allows access without a required external id condition. Update the role's policy with a condition to match '{external_id}' as a external id."
        )

    if not _assume_role_is_allowed(external_sts, aws_role_arn, ExternalId=external_id):
        raise common.IntegrationError(
            f"AWS didn't let PostHog assume the role '{aws_role_arn}'. Check that its trust policy allows "
            f"'{our_aws_role_arn}' to assume it, with an sts:ExternalId condition equal to '{external_id}', "
            "and that the ARN matches the role in IAM."
        )


def validate_aws_credentials(aws_access_key_id: str, aws_secret_access_key: str) -> str:
    """Validate AWS credentials via STS GetCallerIdentity, returning the AWS account id.

    GetCallerIdentity requires no IAM permissions, so it verifies the credentials are valid
    without assuming any particular S3 policy. It hits the fixed global AWS STS endpoint, so
    there is no user-controlled endpoint and no SSRF surface (unlike S3-compatible).

    This runs synchronously on the request thread, so the timeout budget is kept tight:
    a single attempt (no retry) bounds the worst case at ~10s (connect + read) if STS is
    unreachable, rather than blocking the worker while botocore retries.
    """
    import boto3  # noqa: PLC0415 — keeps botocore off the module import path (startup time)
    from botocore.config import Config  # noqa: PLC0415
    from botocore.exceptions import BotoCoreError, ClientError  # noqa: PLC0415

    client = boto3.client(
        "sts",
        aws_access_key_id=aws_access_key_id,
        aws_secret_access_key=aws_secret_access_key,
        config=Config(connect_timeout=5, read_timeout=5, retries={"max_attempts": 1}),
    )
    try:
        identity = client.get_caller_identity()
    except ClientError as e:
        message = e.response.get("Error", {}).get("Message") or str(e)
        raise common.IntegrationError(f"AWS credentials are not valid: {message}")
    except BotoCoreError as e:
        raise common.IntegrationError(f"Could not validate AWS credentials: {e}")

    return identity["Account"]


class AWSRoleBasedIntegration:
    """An AWS integration storing a customer's AWS role."""

    integration: model.Integration
    aws_role_arn: str

    integration_kind: ClassVar[_AWSKindType]

    def __init__(self, integration: IntegrationRecord) -> None:
        if integration.kind != self.integration_kind:
            raise common.IntegrationError(
                "Integration provided is not the expected AWS integration "
                f"(got kind='{integration.kind}', expected kind='{self.integration_kind}')"
            )
        self.integration = model.integration_model(integration)
        try:
            self.aws_role_arn = integration.config["aws_role_arn"]
        except KeyError:
            raise common.IntegrationError("AWS integration is not valid: 'aws_role_arn' missing")

    @property
    def aws_account_id(self) -> str:
        """The AWS account id parsed from the role ARN."""
        return self.aws_role_arn.split(":")[4]

    @classmethod
    def integration_from_config(
        cls,
        team_id: int,
        organization_id: str,
        created_by: "User | None" = None,
        **config,
    ) -> IntegrationRecord:
        name = _return_non_empty_str_from_config_for_aws(config, "name", "A name")
        aws_role_arn = _return_non_empty_str_from_config_for_aws(config, "aws_role_arn", "A valid role ARN")

        if not is_unique_aws_role_by_organization_id(aws_role_arn, organization_id):
            raise ValidationError("Cannot create AWS integration: Invalid role")

        extra = cls.read_extra_configuration_parameters(**config)

        validate_aws_role_arn(
            aws_role_arn=aws_role_arn,
            our_aws_role_arn=cls.our_aws_role_arn(),
            external_id=f"posthog-{organization_id}",
        )

        return _create_unique_named_integration(
            team_id=team_id,
            kind=cls.integration_kind,
            name=name,
            config={"name": name, "aws_role_arn": aws_role_arn, **extra},
            sensitive_config={},
            created_by=created_by,
        )

    @staticmethod
    def read_extra_configuration_parameters(**config) -> dict[str, Any]:
        """Subclasses can override this to do further processing on the configuration."""
        return {}

    @classmethod
    def our_aws_role_arn(cls) -> str:
        """The PostHog role that assumes the customer's role, which the customer's trust policy must name.

        Each subclass names its own setting. A product that adopts this integration then chooses its
        PostHog role explicitly, instead of inheriting the role of another product.
        """
        raise NotImplementedError


class AWSS3RoleBasedIntegration(AWSRoleBasedIntegration):
    """An AWS S3 integration storing a customer's AWS role."""

    integration_kind: ClassVar[Literal[model.Integration.IntegrationKind.AWS_S3]] = (
        model.Integration.IntegrationKind.AWS_S3
    )

    @classmethod
    def our_aws_role_arn(cls) -> str:
        return get_or_settings("BATCH_EXPORT_S3_EXTERNAL_ROLE_ARN", CredentialsCaller.INTEGRATIONS)


class AWSKinesisRoleBasedIntegration(AWSRoleBasedIntegration):
    """An AWS Kinesis integration storing a customer's AWS role."""

    integration_kind: ClassVar[Literal[model.Integration.IntegrationKind.AWS_KINESIS]] = (
        model.Integration.IntegrationKind.AWS_KINESIS
    )

    @classmethod
    def our_aws_role_arn(cls) -> str:
        return settings.CDP_AWS_EXTERNAL_ROLE_ARN


class AWSWarehouseSourcesRoleBasedIntegration(AWSRoleBasedIntegration):
    """A customer's AWS role that data warehouse sources read with, through the warehouse sources PostHog role."""

    integration_kind: ClassVar[Literal[model.Integration.IntegrationKind.AWS_WAREHOUSE_SOURCES]] = (
        model.Integration.IntegrationKind.AWS_WAREHOUSE_SOURCES
    )

    @classmethod
    def our_aws_role_arn(cls) -> str:
        if not settings.WAREHOUSE_SOURCES_AWS_ROLE_ARN:
            raise common.IntegrationError("Connecting with an AWS role is not available on this PostHog instance.")
        return settings.WAREHOUSE_SOURCES_AWS_ROLE_ARN


def _return_redshift_groups(**config) -> list[str] | None:
    if (groups := config.get("groups")) is not None:
        if not isinstance(groups, list) or any(not isinstance(group, str) for group in groups) or len(groups) < 1:
            raise common.IntegrationError("Groups must be a list of at least one string")

        return groups
    return None


def _return_redshift_auto_create(**config) -> bool | None:
    if (auto_create := config.get("auto_create")) is not None:
        if not isinstance(auto_create, bool):
            raise common.IntegrationError("Auto create can only be True or False")

        return auto_create
    return None


AWS_REDSHIFT_SERVERLESS_WORKGROUP_ARN_RE = re.compile(
    r"^arn:aws(-[a-z-]+)?:redshift-serverless:[a-z0-9-]+:\d{12}:workgroup/.+"
)


@frozen
class RedshiftProvisionedCluster:
    """A provisioned Redshift cluster parsed from its endpoint hostname."""

    cluster_identifier: str
    region: str


@frozen
class RedshiftServerlessWorkgroup:
    """A Redshift Serverless workgroup parsed from its endpoint hostname."""

    workgroup: str
    account_id: str
    region: str


def parse_redshift_host(host: str) -> RedshiftProvisionedCluster | RedshiftServerlessWorkgroup:
    """Parse a Redshift endpoint hostname into its cluster or workgroup location.

    The IAM role and access key integrations need this to ask AWS for temporary database
    credentials, because the AWS APIs take the cluster or workgroup name, not the host.
    """
    match host.split(".", maxsplit=3):
        case [cluster_identifier, _, region, "redshift.amazonaws.com"]:
            return RedshiftProvisionedCluster(cluster_identifier=cluster_identifier, region=region)
        case [workgroup, account_id, region, "redshift-serverless.amazonaws.com"]:
            return RedshiftServerlessWorkgroup(workgroup=workgroup, account_id=account_id, region=region)
        case _:
            raise common.IntegrationError(
                f"Redshift host '{host}' is not a recognized AWS Redshift endpoint. Expected "
                "'<cluster>.<id>.<region>.redshift.amazonaws.com' or "
                "'<workgroup>.<account>.<region>.redshift-serverless.amazonaws.com'"
            )


def _return_redshift_workgroup_arn(**config) -> str | None:
    if (workgroup_arn := config.get("workgroup_arn")) is not None:
        if not isinstance(workgroup_arn, str) or not AWS_REDSHIFT_SERVERLESS_WORKGROUP_ARN_RE.match(workgroup_arn):
            raise common.IntegrationError("Workgroup ARN must be a valid Redshift Serverless workgroup ARN")

        return workgroup_arn
    return None


def _return_extra_redshift_configuration(**config) -> dict[str, Any]:
    user = _return_non_empty_str_from_config_for_aws(config, "user", "Username")

    extra: dict[str, Any] = {"user": user}

    if (groups := _return_redshift_groups(**config)) is not None:
        extra["groups"] = groups

    if (auto_create := _return_redshift_auto_create(**config)) is not None:
        extra["auto_create"] = auto_create

    if (workgroup_arn := _return_redshift_workgroup_arn(**config)) is not None:
        extra["workgroup_arn"] = workgroup_arn

    return extra


class AWSRedshiftRoleBasedIntegration(AWSRoleBasedIntegration):
    """An AWS Redshift integration storing a customer's AWS role."""

    integration_kind: ClassVar[Literal[model.Integration.IntegrationKind.AWS_REDSHIFT]] = (
        model.Integration.IntegrationKind.AWS_REDSHIFT
    )

    @property
    def user(self) -> str:
        return self.integration.config["user"]

    @property
    def groups(self) -> list[str] | None:
        return self.integration.config.get("groups")

    @property
    def auto_create(self) -> bool | None:
        return self.integration.config.get("auto_create")

    @property
    def workgroup_arn(self) -> str | None:
        """ARN of a Redshift Serverless workgroup, required when the cluster is Serverless."""
        return self.integration.config.get("workgroup_arn")

    def workgroup_arn_for(self, server: RedshiftServerlessWorkgroup) -> str:
        """Return the workgroup ARN, checked against the workgroup the host points at.

        Workgroup ARNs contain a UUID that cannot be derived from the endpoint hostname,
        so Serverless requires the ARN on the integration to scope the assumed role exactly.
        """
        workgroup_arn = self.workgroup_arn
        if workgroup_arn is None:
            raise common.IntegrationError(
                "A Redshift Serverless workgroup requires 'workgroup_arn' to be set on the integration"
            )

        _, _, _, arn_region, arn_account_id, _ = workgroup_arn.split(":", maxsplit=5)
        if arn_region != server.region or arn_account_id != server.account_id:
            raise common.IntegrationError(
                f"The integration's workgroup ARN '{workgroup_arn}' does not match the region or account "
                f"of the Redshift Serverless host (region '{server.region}', account '{server.account_id}')"
            )
        return workgroup_arn

    @staticmethod
    def read_extra_configuration_parameters(**config) -> dict[str, Any]:
        return _return_extra_redshift_configuration(**config)

    @classmethod
    def our_aws_role_arn(cls) -> str:
        return get_or_settings("BATCH_EXPORT_S3_EXTERNAL_ROLE_ARN", CredentialsCaller.INTEGRATIONS)


class AWSCredentialsIntegration:
    """AWS integration for any service that requires storing long-lived AWS credentials.

    Unlike `S3CompatibleIntegration` it has no `endpoint_url` because an AWS
    integration must never be pointed at an arbitrary endpoint (SSRF boundary).
    """

    integration: model.Integration
    credentials: AWSKeyPair

    integration_kind: ClassVar[_AWSKindType]

    def __init__(self, integration: IntegrationRecord) -> None:
        if integration.kind != self.integration_kind:
            raise common.IntegrationError(
                "Integration provided is not the expected AWS integration "
                f"(got kind='{integration.kind}', expected kind='{self.integration_kind}')"
            )
        self.integration = model.integration_model(integration)
        self.credentials = _read_aws_credentials(self.integration)

    @property
    def aws_account_id(self) -> str | None:
        """The AWS account id resolved from the credentials at create time, if available."""
        return self.integration.config.get("aws_account_id")

    @property
    def aws_access_key_id(self) -> str:
        return self.credentials.access_key_id

    @property
    def aws_secret_access_key(self) -> str:
        return self.credentials.secret_access_key

    @classmethod
    def integration_from_config(
        cls,
        team_id: int,
        created_by: "User | None" = None,
        **config,
    ) -> IntegrationRecord:
        name = _return_non_empty_str_from_config_for_aws(config, "name", "A name")
        aws_access_key_id = _return_non_empty_str_from_config_for_aws(
            config,
            "aws_access_key_id",
            "Access key ID",
        )
        aws_secret_access_key = _return_non_empty_str_from_config_for_aws(
            config, "aws_secret_access_key", "Secret access key"
        )

        # Fail fast on invalid/expired credentials, and capture the (non-sensitive) account id.
        account_id = validate_aws_credentials(aws_access_key_id, aws_secret_access_key)

        # SAFETY: We check that each value is non-empty and str type, and, by
        # validating the credentials directly with AWS, we ensure each of these
        # values is what they say they are. This call is safe.
        credentials = AWSKeyPair.unsafe_from_strings(aws_access_key_id, aws_secret_access_key)

        extra = cls.read_extra_configuration_parameters(**config)

        # `name` is the unencrypted, frontend-visible identifier — never an AWS credential, which is
        # treated as a secret. The account id is non-sensitive and kept for display/debugging.
        return _create_unique_aws_integration(
            team_id=team_id,
            kind=cls.integration_kind,
            name=name,
            account_id=account_id,
            credentials=credentials,
            created_by=created_by,
            **extra,
        )

    @staticmethod
    def read_extra_configuration_parameters(**config) -> dict[str, Any]:
        """Subclasses can override this to do further processing on the configuration."""
        return {}


class AWSS3Integration(AWSCredentialsIntegration):
    """An AWS S3 integration storing reusable AWS credentials.

    Holds only credentials; bucket, region, prefix and other export-specific settings stay on the
    batch export destination config, so one credential can be reused across many buckets/regions.
    """

    integration_kind: ClassVar[Literal[model.Integration.IntegrationKind.AWS_S3]] = (
        model.Integration.IntegrationKind.AWS_S3
    )


class AWSKinesisIntegration(AWSCredentialsIntegration):
    """An AWS Kinesis integration storing reusable AWS credentials.

    Holds only credentials. The stream name and region stay on the destination inputs, so one
    credential can serve many streams.
    """

    integration_kind: ClassVar[Literal[model.Integration.IntegrationKind.AWS_KINESIS]] = (
        model.Integration.IntegrationKind.AWS_KINESIS
    )


class AWSRedshiftIntegration(AWSCredentialsIntegration):
    """An AWS Redshift integration storing reusable AWS credentials."""

    integration_kind: ClassVar[Literal[model.Integration.IntegrationKind.AWS_REDSHIFT]] = (
        model.Integration.IntegrationKind.AWS_REDSHIFT
    )

    @property
    def user(self) -> str:
        return self.integration.config["user"]

    @property
    def groups(self) -> list[str] | None:
        return self.integration.config.get("groups")

    @property
    def auto_create(self) -> bool | None:
        return self.integration.config.get("auto_create")

    @property
    def workgroup_arn(self) -> str | None:
        """ARN of a Redshift Serverless workgroup, required when the cluster is Serverless."""
        return self.integration.config.get("workgroup_arn")

    @staticmethod
    def read_extra_configuration_parameters(**config) -> dict[str, Any]:
        return _return_extra_redshift_configuration(**config)


def _return_non_empty_str_from_config_for_s3_compatible(config: Mapping, key: str, friendly_name: str) -> str:
    return common._return_non_empty_str_from_config(config, key, friendly_name=friendly_name, kind="S3-compatible")


class S3CompatibleIntegration:
    """An S3-compatible storage integration (Cloudflare R2, DigitalOcean Spaces, Hetzner, etc.).

    Holds the same credentials as `AwsS3Integration` plus the provider `endpoint_url` (non-sensitive),
    since credentials are bound to a specific S3-compatible provider. `integration_from_config`
    SSRF-validates `endpoint_url`, so callers don't have to.

    bucket, region, prefix and other export-specific settings stay on the batch export destination
    config, so one credential can be reused across many buckets/regions.
    """

    integration: model.Integration
    credentials: AWSKeyPair
    endpoint_url: str

    def __init__(self, integration: IntegrationRecord) -> None:
        if integration.kind != model.Integration.IntegrationKind.S3_COMPATIBLE:
            raise common.IntegrationError(
                f"Integration provided is not an S3-compatible integration (got kind='{integration.kind}')"
            )
        self.integration = model.integration_model(integration)
        self.credentials = _read_aws_credentials(self.integration)
        try:
            self.endpoint_url = integration.config["endpoint_url"]
        except KeyError:
            raise common.IntegrationError("S3-compatible integration is missing required field: 'endpoint_url'")

    @property
    def aws_access_key_id(self) -> str:
        return self.credentials.access_key_id

    @property
    def aws_secret_access_key(self) -> str:
        return self.credentials.secret_access_key

    @classmethod
    def integration_from_config(
        cls,
        team_id: int,
        created_by: "User | None" = None,
        **config,
    ) -> IntegrationRecord:
        name = _return_non_empty_str_from_config_for_s3_compatible(
            config,
            "name",
            friendly_name="A name",
        )
        aws_access_key_id = _return_non_empty_str_from_config_for_s3_compatible(
            config, "aws_access_key_id", "Access key ID"
        )
        aws_secret_access_key = _return_non_empty_str_from_config_for_s3_compatible(
            config, "aws_secret_access_key", "Secret access key"
        )
        endpoint_url = _return_non_empty_str_from_config_for_s3_compatible(config, "endpoint_url", "Endpoint URL")

        # SSRF protection — credentials must not be testable against an attacker-controlled endpoint.
        allowed, error = is_url_allowed(endpoint_url)
        if not allowed:
            raise common.IntegrationError(f"Invalid endpoint URL: {error}")

        return _create_unique_named_integration(
            team_id=team_id,
            kind=model.Integration.IntegrationKind.S3_COMPATIBLE,
            name=name,
            config={"name": name, "endpoint_url": endpoint_url},
            sensitive_config={
                "aws_access_key_id": aws_access_key_id,
                "aws_secret_access_key": aws_secret_access_key,
            },
            created_by=created_by,
        )


AnyRedshiftIntegration = AWSRedshiftRoleBasedIntegration | AWSRedshiftIntegration | RedshiftIntegration


def redshift_integration_from_record(integration: IntegrationRecord) -> AnyRedshiftIntegration:
    """Wrap an `aws-redshift` integration in the class its stored config belongs to.

    The kind covers three classes, told apart only by which keys the integration stores.
    """
    if "aws_role_arn" in (integration.config or {}):
        return AWSRedshiftRoleBasedIntegration(integration)
    if "aws_access_key_id" in (integration.sensitive_config or {}):
        return AWSRedshiftIntegration(integration)
    return RedshiftIntegration(integration)
