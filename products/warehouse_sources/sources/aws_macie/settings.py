from products.warehouse_sources.sources.sdk import IncrementalField, frozen, incremental_field

MACIE_API_VERSION = "2020-01-01"
API_DOCS_URL = "https://docs.aws.amazon.com/macie/latest/APIReference/"


BUCKET_PAGE_SIZE = 50


@frozen
class MacieParent:
    operation: str
    result_key: str
    id_key: str
    child_param: str
    page_size: int | None = 25
    sort_by: str | None = None
    # Column that carries the parent id on each child row, when the child response does not hold it.
    parent_column: str | None = None


BUCKETS_PARENT = MacieParent(
    operation="DescribeBuckets",
    result_key="buckets",
    id_key="bucketArn",
    child_param="resourceArn",
    page_size=BUCKET_PAGE_SIZE,
    sort_by="bucketName",
    parent_column="bucket_arn",
)
CUSTOM_DATA_IDENTIFIERS_PARENT = MacieParent(
    operation="ListCustomDataIdentifiers", result_key="items", id_key="id", child_param="id"
)
CLASSIFICATION_SCOPES_PARENT = MacieParent(
    operation="ListClassificationScopes",
    result_key="classificationScopes",
    id_key="id",
    child_param="id",
    page_size=None,
)


@frozen
class MacieEndpoint:
    operation: str
    result_key: str
    primary_keys: tuple[str, ...]
    page_size: int | None = 50
    timestamp_columns: tuple[str, ...] = ()
    # Called once per item of the parent list, with the item id as child_param.
    parent: MacieParent | None = None


MACIE_ENDPOINTS = {
    "findings": MacieEndpoint(
        operation="ListFindings",
        result_key="findingIds",
        primary_keys=("region", "account_id", "id"),
        timestamp_columns=("created_at", "updated_at"),
    ),
    "buckets": MacieEndpoint(
        operation="DescribeBuckets",
        result_key="buckets",
        primary_keys=("bucket_arn",),
        timestamp_columns=("bucket_created_at", "last_updated", "last_automated_discovery_time"),
    ),
    "classification_jobs": MacieEndpoint(
        operation="ListClassificationJobs",
        result_key="items",
        primary_keys=("region", "job_id"),
        timestamp_columns=("created_at",),
    ),
    "members": MacieEndpoint(
        operation="ListMembers",
        result_key="members",
        primary_keys=("region", "account_id"),
        page_size=25,
        timestamp_columns=("invited_at", "updated_at"),
    ),
    "resource_profiles": MacieEndpoint(
        operation="GetResourceProfile",
        result_key="",
        primary_keys=("bucket_arn",),
        page_size=None,
        timestamp_columns=("profile_updated_at",),
        parent=BUCKETS_PARENT,
    ),
    "resource_profile_detections": MacieEndpoint(
        operation="ListResourceProfileDetections",
        result_key="detections",
        primary_keys=("bucket_arn", "id"),
        page_size=25,
        parent=BUCKETS_PARENT,
    ),
    "resource_profile_artifacts": MacieEndpoint(
        operation="ListResourceProfileArtifacts",
        result_key="artifacts",
        primary_keys=("bucket_arn", "arn"),
        page_size=None,
        parent=BUCKETS_PARENT,
    ),
    "usage_statistics": MacieEndpoint(
        operation="GetUsageStatistics",
        result_key="records",
        primary_keys=("region", "account_id"),
        page_size=25,
        timestamp_columns=("free_trial_start_date", "automated_discovery_free_trial_start_date"),
    ),
    "custom_data_identifiers": MacieEndpoint(
        operation="GetCustomDataIdentifier",
        result_key="",
        primary_keys=("region", "id"),
        page_size=None,
        timestamp_columns=("created_at",),
        parent=CUSTOM_DATA_IDENTIFIERS_PARENT,
    ),
    "managed_data_identifiers": MacieEndpoint(
        operation="ListManagedDataIdentifiers",
        result_key="items",
        primary_keys=("region", "id"),
        page_size=None,
    ),
    "automated_discovery_accounts": MacieEndpoint(
        operation="ListAutomatedDiscoveryAccounts",
        result_key="items",
        primary_keys=("region", "account_id"),
        page_size=25,
    ),
    "classification_scopes": MacieEndpoint(
        operation="GetClassificationScope",
        result_key="",
        primary_keys=("region", "id"),
        page_size=None,
        parent=CLASSIFICATION_SCOPES_PARENT,
    ),
}
USAGE_TIME_RANGE = "MONTH_TO_DATE"
ENDPOINTS = tuple(MACIE_ENDPOINTS)
INCREMENTAL_FIELDS: dict[str, list[IncrementalField]] = {"findings": [incremental_field("updated_at")]}
ENDPOINT_DESCRIPTIONS = {
    "findings": "Security and sensitive data findings, with affected resources and classification details.",
    "buckets": "S3 bucket inventory, with security settings, object counts, and discovery coverage.",
    "classification_jobs": "Sensitive data discovery jobs, with their status and bucket selection settings.",
    "members": "Accounts associated with the Macie administrator, including former members.",
    "resource_profiles": "Sensitivity profile for each S3 bucket, with counts of analyzed, sensitive, and skipped objects.",
    "resource_profile_detections": "Types of sensitive data that automated discovery found in each S3 bucket, with occurrence counts.",
    "resource_profile_artifacts": "S3 objects that automated discovery selected in each bucket, with the analysis result.",
    "usage_statistics": "Month-to-date Macie usage, quotas, and estimated costs for each account.",
    "custom_data_identifiers": "Custom data identifiers, with their regex, keywords, and severity settings.",
    "managed_data_identifiers": "Managed data identifiers that Macie provides, with the category of sensitive data each detects.",
    "automated_discovery_accounts": "Status of automated sensitive data discovery for each account.",
    "classification_scopes": "Classification scope for automated sensitive data discovery, with the excluded S3 buckets.",
}

PERMISSION_MESSAGE = (
    "Grant the required Macie read permissions: macie2:ListFindings, macie2:GetFindings, "
    "macie2:DescribeBuckets, macie2:ListClassificationJobs, macie2:ListMembers, macie2:GetResourceProfile, "
    "macie2:ListResourceProfileDetections, macie2:ListResourceProfileArtifacts, macie2:GetUsageStatistics, "
    "macie2:ListCustomDataIdentifiers, macie2:GetCustomDataIdentifier, macie2:ListManagedDataIdentifiers, "
    "macie2:ListAutomatedDiscoveryAccounts, macie2:ListClassificationScopes, and macie2:GetClassificationScope. "
    "Enable Macie in the selected region."
)
ERROR_MESSAGES = {
    "AccessDenied": PERMISSION_MESSAGE,
    "UnrecognizedClientException": "AWS rejected the access key. Check the access key ID and secret access key.",
    "InvalidClientTokenId": "AWS rejected the access key. Check the access key ID and secret access key.",
    "InvalidSignatureException": "AWS rejected the signature. Check the secret access key and session token.",
    "SignatureDoesNotMatch": "AWS rejected the signature. Check the secret access key and session token.",
    "ExpiredToken": "The AWS session token expired. Enter new credentials.",
    "SubscriptionRequiredException": "Enable Amazon Macie in the selected AWS account and region.",
    "not subscribed": "Enable Amazon Macie in the selected AWS account and region.",
    "not enabled": "Enable Amazon Macie in the selected AWS account and region.",
}


# The IAM actions this source calls. A role session can use only these.
AWS_SESSION_ACTIONS = (
    "macie2:DescribeBuckets",
    "macie2:GetClassificationScope",
    "macie2:GetCustomDataIdentifier",
    "macie2:GetFindings",
    "macie2:GetResourceProfile",
    "macie2:GetUsageStatistics",
    "macie2:ListAutomatedDiscoveryAccounts",
    "macie2:ListClassificationJobs",
    "macie2:ListClassificationScopes",
    "macie2:ListCustomDataIdentifiers",
    "macie2:ListFindings",
    "macie2:ListManagedDataIdentifiers",
    "macie2:ListMembers",
    "macie2:ListResourceProfileArtifacts",
    "macie2:ListResourceProfileDetections",
)
