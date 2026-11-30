from products.warehouse_sources.sources.sdk import frozen

GLUE_API_VERSION = "2017-03-31"
TARGET_PREFIXES = {GLUE_API_VERSION: "AWSGlue"}
CONTENT_TYPE = "application/x-amz-json-1.1"
REQUEST_TIMEOUT_SECONDS = 60


@frozen
class GlueEndpoint:
    operation: str
    result_key: str
    primary_keys: tuple[str, ...]
    parent: str | None = None
    page_size: int = 100
    timestamp_columns: tuple[str, ...] = ()
    names_only: bool = False
    paginated: bool = True
    missing_is_empty: bool = False
    request_params: tuple[tuple[str, object], ...] = ()


ENDPOINTS: dict[str, GlueEndpoint] = {
    "databases": GlueEndpoint(
        operation="GetDatabases",
        result_key="DatabaseList",
        primary_keys=("region", "name"),
        timestamp_columns=("create_time",),
    ),
    "tables": GlueEndpoint(
        operation="GetTables",
        result_key="TableList",
        primary_keys=("region", "database_name", "name"),
        parent="databases",
        timestamp_columns=("create_time", "update_time", "last_access_time", "last_analyzed_time"),
    ),
    "partitions": GlueEndpoint(
        operation="GetPartitions",
        result_key="Partitions",
        primary_keys=("region", "database_name", "table_name", "partition_values"),
        parent="tables",
        timestamp_columns=("creation_time", "last_access_time", "last_analyzed_time"),
    ),
    "jobs": GlueEndpoint(
        operation="GetJobs",
        result_key="Jobs",
        primary_keys=("region", "name"),
        timestamp_columns=("created_on", "last_modified_on"),
    ),
    "job_runs": GlueEndpoint(
        operation="GetJobRuns",
        result_key="JobRuns",
        primary_keys=("region", "job_name", "id"),
        parent="jobs",
        timestamp_columns=("started_on", "last_modified_on", "completed_on"),
    ),
    "crawlers": GlueEndpoint(
        operation="GetCrawlers",
        result_key="Crawlers",
        primary_keys=("region", "name"),
        timestamp_columns=("creation_time", "last_updated"),
    ),
    "crawls": GlueEndpoint(
        operation="ListCrawls",
        result_key="Crawls",
        primary_keys=("region", "crawler_name", "crawl_id"),
        parent="crawlers",
        timestamp_columns=("start_time", "end_time"),
    ),
    "table_versions": GlueEndpoint(
        operation="GetTableVersions",
        result_key="TableVersions",
        primary_keys=("region", "database_name", "table_name", "version_id"),
        parent="tables",
    ),
    "workflow_runs": GlueEndpoint(
        operation="GetWorkflowRuns",
        result_key="Runs",
        primary_keys=("region", "name", "workflow_run_id"),
        parent="workflow_names",
        timestamp_columns=("started_on", "completed_on"),
    ),
    "data_quality_results": GlueEndpoint(
        operation="ListDataQualityResults",
        result_key="Results",
        primary_keys=("region", "result_id"),
        timestamp_columns=("started_on",),
    ),
    "data_quality_results_v2": GlueEndpoint(
        operation="ListDataQualityResultsV2",
        result_key="Results",
        primary_keys=("region", "result_id"),
        timestamp_columns=("result_published_on",),
    ),
    "column_statistics": GlueEndpoint(
        operation="GetColumnStatisticsForTable",
        result_key="ColumnStatisticsList",
        primary_keys=("region", "database_name", "table_name", "column_name"),
        parent="tables",
        timestamp_columns=("analyzed_time",),
        paginated=False,
    ),
    "table_optimizer_runs": GlueEndpoint(
        operation="ListTableOptimizerRuns",
        result_key="TableOptimizerRuns",
        primary_keys=("region", "database_name", "table_name", "type", "start_timestamp"),
        parent="tables",
        timestamp_columns=("start_timestamp", "end_timestamp"),
        missing_is_empty=True,
    ),
    "sessions": GlueEndpoint(
        operation="ListSessions",
        result_key="Sessions",
        primary_keys=("region", "id"),
        timestamp_columns=("created_on", "completed_on"),
    ),
    "data_quality_rulesets": GlueEndpoint(
        operation="ListDataQualityRulesets",
        result_key="Rulesets",
        primary_keys=("region", "name"),
        timestamp_columns=("created_on", "last_modified_on"),
    ),
    "triggers": GlueEndpoint(
        operation="GetTriggers",
        result_key="Triggers",
        primary_keys=("region", "name"),
    ),
    "schema_registries": GlueEndpoint(
        operation="ListRegistries",
        result_key="Registries",
        primary_keys=("region", "registry_arn"),
    ),
    "schemas": GlueEndpoint(
        operation="ListSchemas",
        result_key="Schemas",
        primary_keys=("region", "schema_arn"),
    ),
    "schema_versions": GlueEndpoint(
        operation="ListSchemaVersions",
        result_key="Schemas",
        primary_keys=("region", "schema_arn", "schema_version_id"),
        parent="schemas",
        missing_is_empty=True,
    ),
    "connections": GlueEndpoint(
        operation="GetConnections",
        result_key="ConnectionList",
        primary_keys=("region", "name"),
        timestamp_columns=("creation_time", "last_updated_time", "last_connection_validation_time"),
        request_params=(("HidePassword", True),),
    ),
    "data_quality_ruleset_evaluation_runs": GlueEndpoint(
        operation="ListDataQualityRulesetEvaluationRuns",
        result_key="Runs",
        primary_keys=("region", "run_id"),
        timestamp_columns=("started_on",),
    ),
    # BatchGetWorkflows accepts at most 25 names, the same as the ListWorkflows page size.
    "workflows": GlueEndpoint(
        operation="BatchGetWorkflows",
        result_key="Workflows",
        primary_keys=("region", "name"),
        parent="workflow_names",
        timestamp_columns=("created_on", "last_modified_on"),
        paginated=False,
        request_params=(("IncludeGraph", True),),
    ),
    "crawler_metrics": GlueEndpoint(
        operation="GetCrawlerMetrics",
        result_key="CrawlerMetricsList",
        primary_keys=("region", "crawler_name"),
    ),
    "classifiers": GlueEndpoint(
        operation="GetClassifiers",
        result_key="Classifiers",
        primary_keys=("region", "name"),
        timestamp_columns=("creation_time", "last_updated"),
    ),
}

# GetColumnStatisticsForTable accepts at most 100 column names per request.
COLUMN_STATISTICS_BATCH_SIZE = 100
TABLE_OPTIMIZER_TYPES = ("compaction", "retention", "orphan_file_deletion")
# Workflow graphs hold job arguments and run properties, so their responses are not copied into HTTP samples.
NO_CAPTURE_ENDPOINTS = frozenset({"workflows"})
CLASSIFIER_TYPES = {
    "GrokClassifier": "grok",
    "XMLClassifier": "xml",
    "JsonClassifier": "json",
    "CsvClassifier": "csv",
}

# ListWorkflows returns only names, so it feeds the workflow tables without being a table of its own.
PARENT_ENDPOINTS: dict[str, GlueEndpoint] = {
    "workflow_names": GlueEndpoint(
        operation="ListWorkflows",
        result_key="Workflows",
        primary_keys=("region", "name"),
        page_size=25,
        names_only=True,
    ),
}

ENDPOINT_DESCRIPTIONS = {
    "databases": "Databases in the account's default Data Catalog.",
    "tables": "Table definitions, columns, and storage metadata for each database.",
    "partitions": "Partition values and storage metadata for each table.",
    "jobs": "Job definitions and execution settings.",
    "job_runs": "Job execution history, status, duration, and resource usage.",
    "crawlers": "Crawler settings, state, and the latest crawl result.",
    "crawls": "Crawl history for each crawler, including duration, status, and DPU usage.",
    "table_versions": "Schema and metadata history for each catalog table.",
    "workflow_runs": "Workflow run history, status, timing, and action statistics.",
    "data_quality_results": "Data quality evaluation runs, with the evaluated table and the job run.",
    "data_quality_results_v2": "Data quality results published from any supported engine, with the evaluated table and run context.",
    "column_statistics": "Column statistics for each catalog table, such as null counts, distinct values, and value ranges.",
    "table_optimizer_runs": "Compaction, snapshot retention, and orphan file deletion runs for each Iceberg table.",
    "sessions": "Interactive sessions, with status, duration, and compute use.",
    "data_quality_rulesets": "Data quality ruleset metadata, with the target table and the rule count.",
    "triggers": "Triggers, with the schedules and conditions that start jobs and crawlers. Job arguments are not synced.",
    "schema_registries": "Schema registries in the account.",
    "schemas": "Schemas in every schema registry, with their status.",
    "schema_versions": "Version history for each schema registry schema.",
    "connections": "Connections that jobs and crawlers use to reach data stores. Passwords and other secrets are not synced.",
    "data_quality_ruleset_evaluation_runs": "Data quality ruleset evaluation runs, with status, start time, and the evaluated data source.",
    "workflows": "Workflow definitions, with the graph of jobs, crawlers, and triggers in each workflow. Job arguments and run properties are not synced.",
    "crawler_metrics": "Crawler metrics, such as tables created, updated, and deleted, and the last and median runtimes.",
    "classifiers": "Custom classifiers that crawlers use to find the format of data.",
}

# Connection rows are readable by every project member, so only known non-secret values are kept.
# HidePassword covers only the main password, and the Spark, Athena and Python property maps take
# any key, so those maps are dropped and ConnectionProperties keeps only allowlisted keys.
SAFE_CONNECTION_PROPERTIES = frozenset(
    {
        "HOST",
        "PORT",
        "USERNAME",
        "JDBC_DRIVER_JAR_URI",
        "JDBC_DRIVER_CLASS_NAME",
        "JDBC_ENGINE",
        "JDBC_ENGINE_VERSION",
        "CONFIG_FILES",
        "INSTANCE_ID",
        "JDBC_CONNECTION_URL",
        "JDBC_ENFORCE_SSL",
        "SKIP_CUSTOM_JDBC_CERT_VALIDATION",
        "CONNECTION_URL",
        "KAFKA_BOOTSTRAP_SERVERS",
        "KAFKA_SSL_ENABLED",
        "KAFKA_SKIP_CUSTOM_CERT_VALIDATION",
        "KAFKA_SASL_MECHANISM",
        "KAFKA_SASL_PLAIN_USERNAME",
        "KAFKA_SASL_SCRAM_USERNAME",
        "KAFKA_SASL_SCRAM_SECRETS_ARN",
        "KAFKA_SASL_GSSAPI_SERVICE",
        "KAFKA_SASL_GSSAPI_PRINCIPAL",
        "SECRET_ID",
        "CONNECTOR_URL",
        "CONNECTOR_TYPE",
        "CONNECTOR_CLASS_NAME",
        "ENDPOINT",
        "ENDPOINT_TYPE",
        "ROLE_ARN",
        "REGION",
        "WORKGROUP_NAME",
        "CLUSTER_IDENTIFIER",
        "DATABASE",
    }
)
# URL values can carry user:password@ or password= parameters.
URL_CONNECTION_PROPERTIES = frozenset({"JDBC_CONNECTION_URL", "CONNECTION_URL", "CONNECTOR_URL", "ENDPOINT"})
UNSAFE_CONNECTION_FIELDS = ("SparkProperties", "AthenaProperties", "PythonProperties")
SAFE_AUTHENTICATION_FIELDS = ("AuthenticationType", "SecretArn", "KmsKeyArn")
# TokenUrlParametersMap is free-form and can hold client secrets.
SAFE_OAUTH2_FIELDS = ("OAuth2GrantType", "OAuth2ClientApplication", "TokenUrl")

ERROR_MESSAGES = {
    "AccessDeniedException": "AWS denied access. Grant the required Glue read permissions and check Lake Formation permissions.",
    "AccessDenied": "AWS denied access. Grant the required Glue read permissions and check Lake Formation permissions.",
    "UnrecognizedClientException": "AWS rejected the credentials. Check the access key ID, secret access key, and session token.",
    "InvalidClientTokenId": "AWS rejected the access key ID. Check that the key is active.",
    "SignatureDoesNotMatch": "AWS rejected the signature. Enter the correct secret access key.",
    "InvalidSignatureException": "AWS rejected the signature. Check the secret access key and session token.",
    "ExpiredTokenException": "The AWS session token expired. Enter new credentials.",
    "ExpiredToken": "The AWS session token expired. Enter new credentials.",
    "OptInRequired": "Enable AWS Glue for this account and region, then reconnect.",
    "SubscriptionRequiredException": "Enable AWS Glue for this account and region, then reconnect.",
    "SubscriptionRequired": "Enable AWS Glue for this account and region, then reconnect.",
}

BODY_RETRY_CODES = frozenset(
    {
        "ThrottlingException",
        "Throttling",
        "TooManyRequestsException",
        "OperationTimeoutException",
        "FederationSourceRetryableException",
    }
)


# The IAM actions this source calls. A role session can use only these.
AWS_SESSION_ACTIONS = (
    "glue:BatchGetWorkflows",
    "glue:GetClassifiers",
    "glue:GetColumnStatisticsForTable",
    "glue:GetConnections",
    "glue:GetCrawlerMetrics",
    "glue:GetCrawlers",
    "glue:GetDatabases",
    "glue:GetJobRuns",
    "glue:GetJobs",
    "glue:GetPartitions",
    "glue:GetTable",
    "glue:GetTableVersions",
    "glue:GetTables",
    "glue:GetTriggers",
    "glue:GetWorkflowRuns",
    "glue:ListCrawls",
    "glue:ListDataQualityResults",
    "glue:ListDataQualityResultsV2",
    "glue:ListDataQualityRulesetEvaluationRuns",
    "glue:ListDataQualityRulesets",
    "glue:ListRegistries",
    "glue:ListSchemaVersions",
    "glue:ListSchemas",
    "glue:ListSessions",
    "glue:ListTableOptimizerRuns",
    "glue:ListWorkflows",
)
