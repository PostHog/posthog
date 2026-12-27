/**
 * Auto-generated from the Django backend OpenAPI schema.
 * To modify these types, update the Django serializers or views, then run:
 *   hogli build:openapi
 * Questions or issues? #team-devex on Slack
 *
 * PostHog API - generated
 * OpenAPI spec version: 1.0.0
 */
/**
 * * `events` - Events
 * * `persons` - Persons
 * * `sessions` - Sessions
 * * `hogql` - Hogql
 */
export type BatchExportModelEnumApi = (typeof BatchExportModelEnumApi)[keyof typeof BatchExportModelEnumApi]

export const BatchExportModelEnumApi = {
    Events: 'events',
    Persons: 'persons',
    Sessions: 'sessions',
    Hogql: 'hogql',
} as const

/**
 * * `AwsS3` - Aws S3
 * * `S3Compatible` - S3 Compatible
 * * `Snowflake` - Snowflake
 * * `Postgres` - Postgres
 * * `Redshift` - Redshift
 * * `BigQuery` - Bigquery
 * * `Databricks` - Databricks
 * * `AzureBlob` - Azure Blob
 * * `Workflows` - Workflows
 * * `HTTP` - Http
 * * `NoOp` - Noop
 * * `FileDownload` - File Download
 */
export type BatchExportDestinationTypeEnumApi =
    (typeof BatchExportDestinationTypeEnumApi)[keyof typeof BatchExportDestinationTypeEnumApi]

export const BatchExportDestinationTypeEnumApi = {
    AwsS3: 'AwsS3',
    S3Compatible: 'S3Compatible',
    Snowflake: 'Snowflake',
    Postgres: 'Postgres',
    Redshift: 'Redshift',
    BigQuery: 'BigQuery',
    Databricks: 'Databricks',
    AzureBlob: 'AzureBlob',
    Workflows: 'Workflows',
    Http: 'HTTP',
    NoOp: 'NoOp',
    FileDownload: 'FileDownload',
} as const

export type DatabricksDestinationConfigApiType =
    (typeof DatabricksDestinationConfigApiType)[keyof typeof DatabricksDestinationConfigApiType]

export const DatabricksDestinationConfigApiType = {
    Databricks: 'Databricks',
} as const

/**
 * Typed configuration for a Databricks batch-export destination.
 *
 * Credentials live in the linked Integration, not in this config. Mirrors
 * `DatabricksBatchExportInputs` in `products/batch_exports/backend/service.py`.
 */
export interface DatabricksDestinationConfigApi {
    /** Whether this export reads the new events table. Use it to try the new table on one export, such as a copy of a production export, before your other exports move. Setting it to false does not keep the export on the old table after all exports move. */
    use_new_events_schema?: boolean
    /** Databricks SQL warehouse HTTP path. */
    http_path: string
    /** Unity Catalog name. */
    catalog: string
    /** Schema (database) name inside the catalog. */
    schema: string
    /** Destination table name. */
    table_name: string
    /** Whether to use the Databricks VARIANT type for JSON-like columns. */
    use_variant_type?: boolean
    /** Whether to let Databricks evolve the destination table schema automatically. */
    use_automatic_schema_evolution?: boolean
    type: DatabricksDestinationConfigApiType
}

/**
 * * `brotli` - brotli
 * * `gzip` - gzip
 * * `lz4` - lz4
 * * `snappy` - snappy
 * * `zstd` - zstd
 */
export type CompressionEnumApi = (typeof CompressionEnumApi)[keyof typeof CompressionEnumApi]

export const CompressionEnumApi = {
    Brotli: 'brotli',
    Gzip: 'gzip',
    Lz4: 'lz4',
    Snappy: 'snappy',
    Zstd: 'zstd',
} as const

/**
 * * `Parquet` - Parquet
 * * `JSONLines` - JSONLines
 */
export type FileFormatEnumApi = (typeof FileFormatEnumApi)[keyof typeof FileFormatEnumApi]

export const FileFormatEnumApi = {
    Parquet: 'Parquet',
    JSONLines: 'JSONLines',
} as const

export type AzureBlobDestinationConfigApiType =
    (typeof AzureBlobDestinationConfigApiType)[keyof typeof AzureBlobDestinationConfigApiType]

export const AzureBlobDestinationConfigApiType = {
    AzureBlob: 'AzureBlob',
} as const

/**
 * Typed configuration for an Azure Blob Storage batch-export destination.
 *
 * Credentials live in the linked Integration, not in this config. Mirrors
 * `AzureBlobBatchExportInputs` in `products/batch_exports/backend/service.py`.
 */
export interface AzureBlobDestinationConfigApi {
    /** Whether this export reads the new events table. Use it to try the new table on one export, such as a copy of a production export, before your other exports move. Setting it to false does not keep the export on the old table after all exports move. */
    use_new_events_schema?: boolean
    /** Azure Blob Storage container name. */
    container_name: string
    /** Object key prefix applied to every exported file. */
    prefix?: string
    /** Optional compression codec applied to exported files. Valid codecs depend on file_format.
     *
     * * `brotli` - brotli
     * * `gzip` - gzip
     * * `lz4` - lz4
     * * `snappy` - snappy
     * * `zstd` - zstd */
    compression?: CompressionEnumApi | null
    /** File format used for exported objects.
     *
     * * `JSONLines` - JSONLines
     * * `Parquet` - Parquet */
    file_format?: FileFormatEnumApi
    /**
     * If set, rolls to a new file once the current file exceeds this size in MB.
     * @nullable
     */
    max_file_size_mb?: number | null
    /** Whether Parquet files keep the compression codec in their extension, for example '.parquet.zst' rather than '.parquet'. Parquet records its codec inside the file, so new exports leave it out. An export that already wrote Parquet files before this setting existed keeps it, so that pipelines matching on the old names do not break. Has no effect on JSON Lines, which always carries the codec in its extension. */
    legacy_parquet_extension?: boolean
    type: AzureBlobDestinationConfigApiType
}

/**
 * * `HOUR` - HOUR
 * * `DAY` - DAY
 * * `MONTH` - MONTH
 * * `YEAR` - YEAR
 */
export type PartitioningGranularityEnumApi =
    (typeof PartitioningGranularityEnumApi)[keyof typeof PartitioningGranularityEnumApi]

export const PartitioningGranularityEnumApi = {
    Hour: 'HOUR',
    Day: 'DAY',
    Month: 'MONTH',
    Year: 'YEAR',
} as const

export type BigQueryDestinationConfigApiType =
    (typeof BigQueryDestinationConfigApiType)[keyof typeof BigQueryDestinationConfigApiType]

export const BigQueryDestinationConfigApiType = {
    BigQuery: 'BigQuery',
} as const

/**
 * Typed configuration for a BigQuery batch-export destination.
 *
 * Credentials live in the linked Integration, not in this config. Mirrors the
 * non-credential fields of `BigQueryBatchExportInputs` in
 * `products/batch_exports/backend/service.py`.
 */
export interface BigQueryDestinationConfigApi {
    /** Whether this export reads the new events table. Use it to try the new table on one export, such as a copy of a production export, before your other exports move. Setting it to false does not keep the export on the old table after all exports move. */
    use_new_events_schema?: boolean
    /** BigQuery dataset ID to write to. */
    dataset_id: string
    /** BigQuery table ID inside the dataset. */
    table_id?: string
    /** Whether to export 'properties', 'set', and 'set_once' fields as the BigQuery JSON type rather than STRING. Cannot be changed after the export is created. */
    use_json_type?: boolean
    /** Time granularity used to partition the BigQuery table by 'timestamp'. Cannot be changed after the export is created.
     *
     * * `HOUR` - HOUR
     * * `DAY` - DAY
     * * `MONTH` - MONTH
     * * `YEAR` - YEAR */
    partitioning_granularity?: PartitioningGranularityEnumApi
    type: BigQueryDestinationConfigApiType
}

export type PostgresDestinationConfigApiType =
    (typeof PostgresDestinationConfigApiType)[keyof typeof PostgresDestinationConfigApiType]

export const PostgresDestinationConfigApiType = {
    Postgres: 'Postgres',
} as const

/**
 * Typed configuration for a PostgreSQL batch-export destination.
 *
 * Connection credentials live in the linked Integration, never here. Mirrors the
 * non-credential fields of `PostgresBatchExportInputs` in `products/batch_exports/backend/service.py`.
 */
export interface PostgresDestinationConfigApi {
    /** Whether this export reads the new events table. Use it to try the new table on one export, such as a copy of a production export, before your other exports move. Setting it to false does not keep the export on the old table after all exports move. */
    use_new_events_schema?: boolean
    /** PostgreSQL database name to connect to. */
    database: string
    /** PostgreSQL schema name containing the destination table. */
    schema?: string
    /** PostgreSQL table name to write exported rows into. */
    table_name?: string
    /** Legacy SSL option for direct credential configuration. Ignored when using a PostgreSQL integration. */
    has_self_signed_cert?: boolean
    type: PostgresDestinationConfigApiType
}

export type AwsS3DestinationConfigApiType =
    (typeof AwsS3DestinationConfigApiType)[keyof typeof AwsS3DestinationConfigApiType]

export const AwsS3DestinationConfigApiType = {
    AwsS3: 'AwsS3',
} as const

/**
 * Typed configuration for an AWS S3 batch-export destination.
 *
 * AWS credentials live in the linked aws-s3 Integration. Mirrors the non-credential fields of
 * `AwsS3BatchExportInputs` in `products/batch_exports/backend/service.py`.
 */
export interface AwsS3DestinationConfigApi {
    /** Whether this export reads the new events table. Use it to try the new table on one export, such as a copy of a production export, before your other exports move. Setting it to false does not keep the export on the old table after all exports move. */
    use_new_events_schema?: boolean
    /** Name of the destination bucket. */
    bucket_name: string
    /** Region the bucket is in (e.g. 'us-east-1'). */
    region: string
    /** Object key prefix applied to every exported file. */
    prefix: string
    /** Optional compression codec applied to exported files. Valid codecs depend on file_format.
     *
     * * `brotli` - brotli
     * * `gzip` - gzip
     * * `lz4` - lz4
     * * `snappy` - snappy
     * * `zstd` - zstd */
    compression?: CompressionEnumApi | null
    /** File format used for exported objects.
     *
     * * `Parquet` - Parquet
     * * `JSONLines` - JSONLines */
    file_format?: FileFormatEnumApi
    /**
     * If set, rolls to a new file once the current file exceeds this size in MB.
     * @nullable
     */
    max_file_size_mb?: number | null
    /** Whether Parquet files keep the compression codec in their extension, for example '.parquet.zst' rather than '.parquet'. Parquet records its codec inside the file, so new exports leave it out. An export that already wrote Parquet files before this setting existed keeps it, so that pipelines matching on the old names do not break. Has no effect on JSON Lines, which always carries the codec in its extension. */
    legacy_parquet_extension?: boolean
    /**
     * Optional S3 server-side encryption algorithm (e.g. 'AES256' or 'aws:kms').
     * @nullable
     */
    encryption?: string | null
    /**
     * KMS key ID to use when encryption is 'aws:kms'.
     * @nullable
     */
    kms_key_id?: string | null
    type: AwsS3DestinationConfigApiType
}

export type S3CompatibleDestinationConfigApiType =
    (typeof S3CompatibleDestinationConfigApiType)[keyof typeof S3CompatibleDestinationConfigApiType]

export const S3CompatibleDestinationConfigApiType = {
    S3Compatible: 'S3Compatible',
} as const

/**
 * Typed configuration for an S3-compatible batch-export destination (Cloudflare R2,
 * DigitalOcean Spaces, etc.).
 *
 * Credentials and the provider `endpoint_url` live in the linked s3-compatible Integration.
 * Mirrors the non-credential fields of `S3CompatibleBatchExportInputs` in
 * `products/batch_exports/backend/service.py`.
 */
export interface S3CompatibleDestinationConfigApi {
    /** Whether this export reads the new events table. Use it to try the new table on one export, such as a copy of a production export, before your other exports move. Setting it to false does not keep the export on the old table after all exports move. */
    use_new_events_schema?: boolean
    /** Name of the destination bucket. */
    bucket_name: string
    /** Region the bucket is in (e.g. 'us-east-1'). */
    region: string
    /** Object key prefix applied to every exported file. */
    prefix: string
    /** Optional compression codec applied to exported files. Valid codecs depend on file_format.
     *
     * * `brotli` - brotli
     * * `gzip` - gzip
     * * `lz4` - lz4
     * * `snappy` - snappy
     * * `zstd` - zstd */
    compression?: CompressionEnumApi | null
    /** File format used for exported objects.
     *
     * * `Parquet` - Parquet
     * * `JSONLines` - JSONLines */
    file_format?: FileFormatEnumApi
    /**
     * If set, rolls to a new file once the current file exceeds this size in MB.
     * @nullable
     */
    max_file_size_mb?: number | null
    /** Whether Parquet files keep the compression codec in their extension, for example '.parquet.zst' rather than '.parquet'. Parquet records its codec inside the file, so new exports leave it out. An export that already wrote Parquet files before this setting existed keeps it, so that pipelines matching on the old names do not break. Has no effect on JSON Lines, which always carries the codec in its extension. */
    legacy_parquet_extension?: boolean
    /** Use virtual-hosted-style addressing rather than path-style. */
    use_virtual_style_addressing?: boolean
    type: S3CompatibleDestinationConfigApiType
}

export type SnowflakeDestinationConfigApiType =
    (typeof SnowflakeDestinationConfigApiType)[keyof typeof SnowflakeDestinationConfigApiType]

export const SnowflakeDestinationConfigApiType = {
    Snowflake: 'Snowflake',
} as const

/**
 * Typed configuration for a Snowflake batch-export destination.
 *
 * Account, user, authentication type and credentials live in the linked Integration, never here.
 * Mirrors the non-credential fields of `SnowflakeBatchExportInputs` in
 * `products/batch_exports/backend/service.py`.
 */
export interface SnowflakeDestinationConfigApi {
    /** Whether this export reads the new events table. Use it to try the new table on one export, such as a copy of a production export, before your other exports move. Setting it to false does not keep the export on the old table after all exports move. */
    use_new_events_schema?: boolean
    /** Snowflake database to write to. */
    database: string
    /** Snowflake compute warehouse to use. */
    warehouse: string
    /** Schema inside the database containing the destination table. */
    schema: string
    /** Destination table name. */
    table_name?: string
    /**
     * Optional Snowflake role to assume for the session.
     * @nullable
     */
    role?: string | null
    type: SnowflakeDestinationConfigApiType
}

/**
 * * `varchar` - varchar
 * * `super` - super
 */
export type PropertiesDataTypeEnumApi = (typeof PropertiesDataTypeEnumApi)[keyof typeof PropertiesDataTypeEnumApi]

export const PropertiesDataTypeEnumApi = {
    Varchar: 'varchar',
    Super: 'super',
} as const

/**
 * * `INSERT` - INSERT
 * * `COPY` - COPY
 */
export type RedshiftExportModeEnumApi = (typeof RedshiftExportModeEnumApi)[keyof typeof RedshiftExportModeEnumApi]

export const RedshiftExportModeEnumApi = {
    Insert: 'INSERT',
    Copy: 'COPY',
} as const

/**
 * S3 staging configuration for a Redshift batch export running in COPY mode.
 */
export interface RedshiftCopyInputsApi {
    /** S3 bucket where files are staged before the Redshift COPY. */
    s3_bucket: string
    /** AWS region of the staging S3 bucket. */
    region_name: string
    /** Key prefix for staged files in the S3 bucket. */
    s3_key_prefix: string
    /** Authorization for Redshift to read staged files during COPY: an IAM role ARN or an AWS S3 integration ID. */
    authorization: number | string
    /** AWS S3 integration ID used to stage files in the S3 bucket. */
    bucket_credentials: number
}

export type RedshiftDestinationConfigApiType =
    (typeof RedshiftDestinationConfigApiType)[keyof typeof RedshiftDestinationConfigApiType]

export const RedshiftDestinationConfigApiType = {
    Redshift: 'Redshift',
} as const

/**
 * Typed configuration for a Redshift batch-export destination.
 *
 * Connection credentials live in the linked Integration, never here. Mirrors the non-credential fields of `RedshiftBatchExportInputs` in
 * `products/batch_exports/backend/service.py`.
 */
export interface RedshiftDestinationConfigApi {
    /** Whether this export reads the new events table. Use it to try the new table on one export, such as a copy of a production export, before your other exports move. Setting it to false does not keep the export on the old table after all exports move. */
    use_new_events_schema?: boolean
    /** Redshift database name to connect to. */
    database: string
    /** Redshift cluster or Serverless workgroup endpoint. Required when using an AWS Redshift integration; plain Redshift integrations store the host themselves. */
    host?: string
    /** Redshift schema name containing the destination table. */
    schema?: string
    /** Redshift table name to write exported rows into. */
    table_name?: string
    /** Port the Redshift server listens on. */
    port?: number
    /** Data type used for JSON-like columns such as event properties.
     *
     * * `varchar` - varchar
     * * `super` - super */
    properties_data_type?: PropertiesDataTypeEnumApi
    /** How rows reach Redshift: batched INSERT statements, or COPY from files staged in S3.
     *
     * * `INSERT` - INSERT
     * * `COPY` - COPY */
    mode?: RedshiftExportModeEnumApi
    /** S3 staging configuration, required when mode is 'COPY'. */
    copy_inputs?: RedshiftCopyInputsApi
    type: RedshiftDestinationConfigApiType
}

export type BatchExportDestinationConfigApi =
    | DatabricksDestinationConfigApi
    | AzureBlobDestinationConfigApi
    | BigQueryDestinationConfigApi
    | PostgresDestinationConfigApi
    | AwsS3DestinationConfigApi
    | S3CompatibleDestinationConfigApi
    | SnowflakeDestinationConfigApi
    | RedshiftDestinationConfigApi

/**
 * Serializer for an BatchExportDestination model.
 *
 * The `config` field is polymorphic and typed only for destinations that keep
 * credentials in the linked Integration (currently Databricks, AzureBlob, BigQuery, Postgres,
 * AwsS3, S3Compatible, Snowflake, Redshift). Other destination types accept the same JSON shape
 * but without a typed OpenAPI schema. Secret fields are stripped from `config` on read.
 */
export interface BatchExportDestinationApi {
    /** A choice of supported BatchExportDestination types.
     *
     * * `AwsS3` - Aws S3
     * * `S3Compatible` - S3 Compatible
     * * `Snowflake` - Snowflake
     * * `Postgres` - Postgres
     * * `Redshift` - Redshift
     * * `BigQuery` - Bigquery
     * * `Databricks` - Databricks
     * * `AzureBlob` - Azure Blob
     * * `Workflows` - Workflows
     * * `HTTP` - Http
     * * `NoOp` - Noop
     * * `FileDownload` - File Download */
    type: BatchExportDestinationTypeEnumApi
    /** Destination-specific configuration. Fields depend on `type`. Credentials for integration-backed destinations (Databricks, AzureBlob, BigQuery, Postgres, AwsS3, S3Compatible, Snowflake, Redshift) are NOT stored here — they live in the linked Integration. Secret fields are stripped from responses. */
    config: BatchExportDestinationConfigApi
    /**
     * The integration for this destination.
     * @nullable
     */
    integration?: number | null
    /**
     * ID of a team-scoped Integration providing credentials, for destinations that authenticate through one. Required for all of them.
     * @nullable
     */
    integration_id?: number | null
}

/**
 * * `hour` - hour
 * * `day` - day
 * * `week` - week
 * * `every 5 minutes` - every 5 minutes
 * * `every 15 minutes` - every 15 minutes
 */
export type BatchExportIntervalEnumApi = (typeof BatchExportIntervalEnumApi)[keyof typeof BatchExportIntervalEnumApi]

export const BatchExportIntervalEnumApi = {
    Hour: 'hour',
    Day: 'day',
    Week: 'week',
    Every5Minutes: 'every 5 minutes',
    Every15Minutes: 'every 15 minutes',
} as const

/**
 * * `Cancelled` - Cancelled
 * * `Completed` - Completed
 * * `ContinuedAsNew` - Continued As New
 * * `Failed` - Failed
 * * `FailedRetryable` - Failed Retryable
 * * `FailedBilling` - Failed Billing
 * * `Terminated` - Terminated
 * * `TimedOut` - Timedout
 * * `Running` - Running
 * * `Starting` - Starting
 */
export type BatchExportRunStatusEnumApi = (typeof BatchExportRunStatusEnumApi)[keyof typeof BatchExportRunStatusEnumApi]

export const BatchExportRunStatusEnumApi = {
    Cancelled: 'Cancelled',
    Completed: 'Completed',
    ContinuedAsNew: 'ContinuedAsNew',
    Failed: 'Failed',
    FailedRetryable: 'FailedRetryable',
    FailedBilling: 'FailedBilling',
    Terminated: 'Terminated',
    TimedOut: 'TimedOut',
    Running: 'Running',
    Starting: 'Starting',
} as const

/**
 * Serializer for a BatchExportRun model.
 */
export interface BatchExportRunApi {
    readonly id: string
    /** The end of the data interval. */
    data_interval_end: string
    /** The status of this run.
     *
     * * `Cancelled` - Cancelled
     * * `Completed` - Completed
     * * `ContinuedAsNew` - Continued As New
     * * `Failed` - Failed
     * * `FailedRetryable` - Failed Retryable
     * * `FailedBilling` - Failed Billing
     * * `Terminated` - Terminated
     * * `TimedOut` - Timedout
     * * `Running` - Running
     * * `Starting` - Starting */
    status: BatchExportRunStatusEnumApi
    /**
     * The number of records that have been exported.
     * @minimum -2147483648
     * @maximum 2147483647
     * @nullable
     */
    records_completed?: number | null
    /**
     * The number of records that failed downstream processing (e.g. hog function execution errors).
     * @minimum -2147483648
     * @maximum 2147483647
     * @nullable
     */
    records_failed?: number | null
    /**
     * The latest error that occurred during this run.
     * @nullable
     */
    latest_error?: string | null
    /**
     * The start of the data interval.
     * @nullable
     */
    data_interval_start?: string | null
    /**
     * An opaque cursor that may be used to resume.
     * @nullable
     */
    cursor?: string | null
    /** The timestamp at which this BatchExportRun was created. */
    readonly created_at: string
    /**
     * The timestamp at which this BatchExportRun finished, successfully or not.
     * @nullable
     */
    finished_at?: string | null
    /** The timestamp at which this BatchExportRun was last updated. */
    readonly last_updated_at: string
    /**
     * The total count of records that should be exported in this BatchExportRun.
     * @minimum -2147483648
     * @maximum 2147483647
     * @nullable
     */
    records_total_count?: number | null
    /**
     * The number of bytes that have been exported in this BatchExportRun.
     * @minimum -2147483648
     * @maximum 2147483647
     * @nullable
     */
    bytes_exported?: number | null
    /**
     * The `BatchExport` this run belongs to.
     * @nullable
     */
    readonly batch_export: string | null
    /**
     * The `BatchExportOnDemand` this run belongs to.
     * @nullable
     */
    batch_export_on_demand?: string | null
    /**
     * The backfill this run belongs to.
     * @nullable
     */
    backfill?: string | null
}

export type BounceRatePageViewModeApi = (typeof BounceRatePageViewModeApi)[keyof typeof BounceRatePageViewModeApi]

export const BounceRatePageViewModeApi = {
    CountPageviews: 'count_pageviews',
    UniqUrls: 'uniq_urls',
    UniqPageScreenAutocaptures: 'uniq_page_screen_autocaptures',
} as const

export type FilterLogicalOperatorApi = (typeof FilterLogicalOperatorApi)[keyof typeof FilterLogicalOperatorApi]

export const FilterLogicalOperatorApi = {
    And: 'AND',
    Or: 'OR',
} as const

export type CustomBotFieldApi = (typeof CustomBotFieldApi)[keyof typeof CustomBotFieldApi]

export const CustomBotFieldApi = {
    RawUserAgent: '$raw_user_agent',
    Ip: '$ip',
    Lib: '$lib',
    Host: '$host',
    Pathname: '$pathname',
    CurrentUrl: '$current_url',
    Browser: '$browser',
    Os: '$os',
    BrowserLanguage: '$browser_language',
    ScreenWidth: '$screen_width',
    ScreenHeight: '$screen_height',
    GeoipCountryCode: '$geoip_country_code',
    Referrer: '$referrer',
    ReferringDomain: '$referring_domain',
} as const

export type CustomBotMatcherApi = (typeof CustomBotMatcherApi)[keyof typeof CustomBotMatcherApi]

export const CustomBotMatcherApi = {
    Contains: 'contains',
    Regex: 'regex',
    Exact: 'exact',
    Cidr: 'cidr',
} as const

export interface CustomBotConditionApi {
    id: string
    /** The event property this condition reads. */
    key: CustomBotFieldApi
    matcher: CustomBotMatcherApi
    /** Matched against the property named by `key`. */
    pattern: string
}

export interface CustomBotRuleApi {
    /** Reported by `$virt_traffic_category`. Defaults to `custom`. */
    category?: string | null
    /** Whether every condition must match (AND) or any one of them (OR). */
    combiner: FilterLogicalOperatorApi
    id: string
    items: CustomBotConditionApi[]
    /** Reported by `$virt_bot_name` and `$virt_bot_operator` when the rule matches. */
    name: string
}

export type CustomChannelFieldApi = (typeof CustomChannelFieldApi)[keyof typeof CustomChannelFieldApi]

export const CustomChannelFieldApi = {
    UtmSource: 'utm_source',
    UtmMedium: 'utm_medium',
    UtmCampaign: 'utm_campaign',
    ReferringDomain: 'referring_domain',
    Url: 'url',
    Pathname: 'pathname',
    Hostname: 'hostname',
} as const

export type CustomChannelOperatorApi = (typeof CustomChannelOperatorApi)[keyof typeof CustomChannelOperatorApi]

export const CustomChannelOperatorApi = {
    Exact: 'exact',
    IsNot: 'is_not',
    IsSet: 'is_set',
    IsNotSet: 'is_not_set',
    Icontains: 'icontains',
    NotIcontains: 'not_icontains',
    Regex: 'regex',
    NotRegex: 'not_regex',
} as const

export interface CustomChannelConditionApi {
    id: string
    key: CustomChannelFieldApi
    op: CustomChannelOperatorApi
    value?: string | string[] | null
}

export interface CustomChannelRuleApi {
    channel_type: string
    combiner: FilterLogicalOperatorApi
    id: string
    items: CustomChannelConditionApi[]
}

export interface DataWarehouseEventsModifierApi {
    distinct_id_field: string
    id_field: string
    table_name: string
    timestamp_field: string
}

export type InCohortViaApi = (typeof InCohortViaApi)[keyof typeof InCohortViaApi]

export const InCohortViaApi = {
    Auto: 'auto',
    Leftjoin: 'leftjoin',
    Subquery: 'subquery',
    LeftjoinConjoined: 'leftjoin_conjoined',
} as const

export type InlineCohortCalculationApi = (typeof InlineCohortCalculationApi)[keyof typeof InlineCohortCalculationApi]

export const InlineCohortCalculationApi = {
    Off: 'off',
    Auto: 'auto',
    Always: 'always',
} as const

export type MaterializationModeApi = (typeof MaterializationModeApi)[keyof typeof MaterializationModeApi]

export const MaterializationModeApi = {
    Auto: 'auto',
    LegacyNullAsString: 'legacy_null_as_string',
    LegacyNullAsNull: 'legacy_null_as_null',
    Disabled: 'disabled',
} as const

export type MaterializedColumnsOptimizationModeApi =
    (typeof MaterializedColumnsOptimizationModeApi)[keyof typeof MaterializedColumnsOptimizationModeApi]

export const MaterializedColumnsOptimizationModeApi = {
    Disabled: 'disabled',
    Optimized: 'optimized',
} as const

export type ParserModeApi = (typeof ParserModeApi)[keyof typeof ParserModeApi]

export const ParserModeApi = {
    CppOnly: 'cpp_only',
    CppWithRustShadow: 'cpp_with_rust_shadow',
    CppWithRustPyShadow: 'cpp_with_rust_py_shadow',
    RustWithCppShadow: 'rust_with_cpp_shadow',
    RustOnly: 'rust_only',
    RustPyOnly: 'rust_py_only',
    RustPyWithCppShadow: 'rust_py_with_cpp_shadow',
} as const

export type PersonsArgMaxVersionApi = (typeof PersonsArgMaxVersionApi)[keyof typeof PersonsArgMaxVersionApi]

export const PersonsArgMaxVersionApi = {
    Auto: 'auto',
    V1: 'v1',
    V2: 'v2',
} as const

export type PersonsJoinModeApi = (typeof PersonsJoinModeApi)[keyof typeof PersonsJoinModeApi]

export const PersonsJoinModeApi = {
    Inner: 'inner',
    Left: 'left',
} as const

export type PersonsOnEventsModeApi = (typeof PersonsOnEventsModeApi)[keyof typeof PersonsOnEventsModeApi]

export const PersonsOnEventsModeApi = {
    Disabled: 'disabled',
    PersonIdNoOverridePropertiesOnEvents: 'person_id_no_override_properties_on_events',
    PersonIdOverridePropertiesOnEvents: 'person_id_override_properties_on_events',
    PersonIdOverridePropertiesJoined: 'person_id_override_properties_joined',
} as const

export type PropertyGroupsModeApi = (typeof PropertyGroupsModeApi)[keyof typeof PropertyGroupsModeApi]

export const PropertyGroupsModeApi = {
    Enabled: 'enabled',
    Disabled: 'disabled',
    Optimized: 'optimized',
} as const

export type SessionTableVersionApi = (typeof SessionTableVersionApi)[keyof typeof SessionTableVersionApi]

export const SessionTableVersionApi = {
    Auto: 'auto',
    V1: 'v1',
    V2: 'v2',
    V3: 'v3',
} as const

export type SessionsV2JoinModeApi = (typeof SessionsV2JoinModeApi)[keyof typeof SessionsV2JoinModeApi]

export const SessionsV2JoinModeApi = {
    String: 'string',
    Uuid: 'uuid',
} as const

export interface HogQLQueryModifiersApi {
    bounceRateDurationSeconds?: number | null
    bounceRatePageViewMode?: BounceRatePageViewModeApi | null
    convertToProjectTimezone?: boolean | null
    /** Do not treat a missing user agent as automation on cookieless events. Positive bot signals and custom project rules still apply. Resolved server-side; not intended to be set by clients. */
    cookielessTrafficIsRegular?: boolean | null
    customBotDefinitions?: CustomBotRuleApi[] | null
    customChannelTypeRules?: CustomChannelRuleApi[] | null
    dataWarehouseEventsModifiers?: DataWarehouseEventsModifierApi[] | null
    debug?: boolean | null
    /** If these are provided, the query will fail if these skip indexes are not used */
    forceClickhouseDataSkippingIndexes?: string[] | null
    formatCsvAllowDoubleQuotes?: boolean | null
    /** On a query that filters on a bot classification (`$virt_is_bot`, `$virt_traffic_type` and the related fields and functions), set `ignore_data_skipping_indices` to the minmax indexes of the materialized event columns that the query never reads. ClickHouse otherwise builds a condition from the whole filter for each of them. The rows returned do not change. */
    ignoreUnreadColumnSkipIndexes?: boolean | null
    inCohortVia?: InCohortViaApi | null
    inlineCohortCalculation?: InlineCohortCalculationApi | null
    /** Print the other filters of an events read as an explicit `PREWHERE` when its WHERE filters on a bot classification (`$virt_is_bot`, `$virt_traffic_type` and the related fields and functions), so ClickHouse evaluates the classification after them and does not prepare it again for every part it reads. The rows returned do not change. A read that keeps only bots reads the columns it selects for every row the other filters keep. */
    keepBotClassificationOutOfPrewhere?: boolean | null
    materializationMode?: MaterializationModeApi | null
    /** Reuse eligible bounded event aggregates within one query execution. When unset, the server may enable it via the cloud feature flag. */
    materializeRepeatedCTEs?: boolean | null
    materializedColumnsOptimizationMode?: MaterializedColumnsOptimizationModeApi | null
    /** Merge sibling aggregating LEFT JOINs over federated Postgres tables into one UNION ALL join, so their scans overlap */
    mergeFederatedAggregateJoins?: boolean | null
    /** Replace negated person-property filters in the WHERE of an `events` query (such as `email not_icontains`) with `person_id NOT IN (SELECT id FROM persons WHERE <the filters fail>)`, so the query no longer joins every person. Applies only when every filtered person property has a materialized column, nothing else in the query reads that persons join, and the join would be a LEFT JOIN. */
    negatedPersonFiltersNotIn?: boolean | null
    /** Move eligible non-nullable equality filters from CROSS JOIN queries into ALL INNER JOIN constraints */
    optimizeCrossJoins?: boolean | null
    optimizeJoinedFilters?: boolean | null
    optimizeProjections?: boolean | null
    /** HogQL parser backend; absent → `rust_py_with_cpp_shadow` (rust-py is primary, cpp runs as a sampled shadow). `*_shadow` modes return the primary result and sample-compare against the other parser, reporting divergences without failing the request. The `rust_py_*` modes drive the same hand-rolled Rust parser as `rust_*` but build `posthog.hogql.ast` dataclass instances directly via PyO3, skipping the JSON round-trip. */
    parserMode?: ParserModeApi | null
    /** Push an `id IN (SELECT person_id FROM <left table> WHERE …)` predicate into the joined persons subquery, so the latest-version lookup only reads persons that the outer query's left-table filters can reach. Applies only to a persons join from the query's own FROM table. Unset, it applies to a persons join from `posthog.flag_evaluations` or from the union of events and flag_evaluations, and to no other join. */
    personIdPushdown?: boolean | null
    personsArgMaxVersion?: PersonsArgMaxVersionApi | null
    personsJoinMode?: PersonsJoinModeApi | null
    personsOnEventsMode?: PersonsOnEventsModeApi | null
    propertyGroupsMode?: PropertyGroupsModeApi | null
    pushDownPredicates?: boolean | null
    s3TableUseInvalidColumns?: boolean | null
    /** Filter the sessions join of an events query by its session property filters and run it as a `GLOBAL LEFT JOIN`, so the sessions are read once instead of once per events shard. Applies only when every session filter is an equality or `IN` against non-empty strings, which are false for an event with no matching session. */
    sessionFilterGlobalJoin?: boolean | null
    /** Push a `session_id_v7 IN (SELECT … FROM events WHERE …)` predicate into the raw_sessions subquery to limit aggregation to sessions that participate in the outer events filter. */
    sessionIdPushdown?: boolean | null
    /** Pre-filter raw_sessions aggregation by `session_id_v7 IN (cheap pre-aggregation that only materializes the columns referenced by the outer-WHERE session predicate)`. Useful when the breakdown/SELECT pulls in many session columns (e.g. `$channel_type`) but the filter only references one (e.g. `$entry_current_url`). */
    sessionPropertyPreAggregation?: boolean | null
    sessionTableVersion?: SessionTableVersionApi | null
    /** Padding, in minutes, on each side of the event time range when it filters the sessions table by session start. Defaults to 3 days. It can only narrow the range: values above the default are ignored. Lower it only for a query that keeps just the sessions that start inside its own time range. */
    sessionTimestampBufferMinutes?: number | null
    sessionsV2JoinMode?: SessionsV2JoinModeApi | null
    timings?: boolean | null
    /** Remove provably redundant casts and nullability wrappers (e.g. `toString(String)`, `assumeNotNull(non_nullable)`, dead `ifNull` fallbacks) using inferred expression types */
    typeAwareCastSimplification?: boolean | null
    useMaterializedViews?: boolean | null
    /** Read events from the native JSON events table (`true`) or the legacy events table (`false`). When unset, a staff person's tab switch or `ph_new_events_schema` cookie applies, then the project. A project reads the native table once PostHog has moved it there. Before that, it can opt in early by storing `true` here in its project settings. A stored `false` is ignored. */
    useNewEventsSchema?: boolean | null
    usePreaggregatedIntermediateResults?: boolean | null
    /** Try to automatically convert HogQL queries to use preaggregated tables at the AST level * */
    usePreaggregatedTableTransforms?: boolean | null
    useWebAnalyticsPreAggregatedTables?: boolean | null
    /** Serve filters on the stored session-entry attribution properties (`$channel_type`, `$entry_utm_*`, `$entry_referring_domain`) by recomputing the value from the session's first pageview. Resolved server-side; not intended to be set by clients. */
    webAnalyticsFirstPageviewFilters?: boolean | null
}

/**
 * * `APPEND` - Append
 * * `MERGE` - Merge
 */
export type IncrementalModeEnumApi = (typeof IncrementalModeEnumApi)[keyof typeof IncrementalModeEnumApi]

export const IncrementalModeEnumApi = {
    Append: 'APPEND',
    Merge: 'MERGE',
} as const

/**
 * Serializer for a BatchExport model.
 */
export interface BatchExportApi {
    readonly id: string
    /** The team this belongs to. */
    readonly team_id: number
    /** A human-readable name for this BatchExport. */
    name: string
    /** Which data model to export: events, persons, sessions, or hogql. The hogql model exports the results of hogql_query.
     *
     * * `events` - Events
     * * `persons` - Persons
     * * `sessions` - Sessions
     * * `hogql` - Hogql */
    model?: BatchExportModelEnumApi
    /** Destination configuration (type, config, and optional integration). */
    destination: BatchExportDestinationApi
    /** How often the batch export should run.
     *
     * * `hour` - hour
     * * `day` - day
     * * `week` - week
     * * `every 5 minutes` - every 5 minutes
     * * `every 15 minutes` - every 15 minutes */
    interval: BatchExportIntervalEnumApi
    /** Whether this BatchExport is paused or not. */
    paused?: boolean
    /** The timestamp at which this BatchExport was created. */
    readonly created_at: string
    /** The timestamp at which this BatchExport was last updated. */
    readonly last_updated_at: string
    /**
     * The timestamp at which this BatchExport was last paused.
     * @nullable
     */
    last_paused_at?: string | null
    /**
     * Time before which any Batch Export runs won't be triggered.
     * @nullable
     */
    start_at?: string | null
    /**
     * Time after which any Batch Export runs won't be triggered.
     * @nullable
     */
    end_at?: string | null
    /** The 10 most recent runs of this batch export, ordered newest first. */
    readonly latest_runs: readonly BatchExportRunApi[]
    /**
     * HogQL SELECT query. With model 'hogql', its results are the data exported by every run. The query may reference the {data_interval_start} and {data_interval_end} placeholders, replaced with each run's data interval bounds, for example: WHERE timestamp >= {data_interval_start} AND timestamp < {data_interval_end}. Without them every run exports all rows the query returns. Required when model is 'hogql'.
     * @nullable
     */
    hogql_query?: string | null
    /** HogQL modifiers to use when the query runs, as an object keyed by modifier name, for example {"convertToProjectTimezone": true}. Only supported when 'model' is 'hogql'. Each modifier set here overrides the project modifier with the same name, and the project modifiers apply to all others. If neither sets convertToProjectTimezone, it defaults to false, so timestamps are exported in UTC. Set it to true to export timestamps in the project timezone instead. Unknown modifier names are rejected. On update, the object replaces the modifiers stored on the export, so include every modifier to keep, or send null to remove them all. */
    hogql_modifiers?: HogQLQueryModifiersApi | null
    /**
     * The column or columns in the provided HogQL query that make up the primary key for a HogQL-backed batch export. Required if incremental mode is 'MERGE'.
     * @nullable
     */
    primary_key?: string[] | null
    /**
     * The column or columns in the provided HogQL query that make up the version key for a HogQL-backed batch export.
     * @nullable
     */
    version_key?: string[] | null
    /** How this batch export handles incremental updates.
     *
     * * `APPEND` - Append
     * * `MERGE` - Merge */
    incremental_mode?: IncrementalModeEnumApi
    /** A schema of custom fields to select when exporting data. */
    readonly schema: unknown
    filters?: unknown
    /** IANA timezone name controlling daily and weekly interval boundaries. Defaults to UTC.
     *
     * * `Africa/Abidjan` - Africa/Abidjan
     * * `Africa/Accra` - Africa/Accra
     * * `Africa/Addis_Ababa` - Africa/Addis_Ababa
     * * `Africa/Algiers` - Africa/Algiers
     * * `Africa/Asmara` - Africa/Asmara
     * * `Africa/Asmera` - Africa/Asmera
     * * `Africa/Bamako` - Africa/Bamako
     * * `Africa/Bangui` - Africa/Bangui
     * * `Africa/Banjul` - Africa/Banjul
     * * `Africa/Bissau` - Africa/Bissau
     * * `Africa/Blantyre` - Africa/Blantyre
     * * `Africa/Brazzaville` - Africa/Brazzaville
     * * `Africa/Bujumbura` - Africa/Bujumbura
     * * `Africa/Cairo` - Africa/Cairo
     * * `Africa/Casablanca` - Africa/Casablanca
     * * `Africa/Ceuta` - Africa/Ceuta
     * * `Africa/Conakry` - Africa/Conakry
     * * `Africa/Dakar` - Africa/Dakar
     * * `Africa/Dar_es_Salaam` - Africa/Dar_es_Salaam
     * * `Africa/Djibouti` - Africa/Djibouti
     * * `Africa/Douala` - Africa/Douala
     * * `Africa/El_Aaiun` - Africa/El_Aaiun
     * * `Africa/Freetown` - Africa/Freetown
     * * `Africa/Gaborone` - Africa/Gaborone
     * * `Africa/Harare` - Africa/Harare
     * * `Africa/Johannesburg` - Africa/Johannesburg
     * * `Africa/Juba` - Africa/Juba
     * * `Africa/Kampala` - Africa/Kampala
     * * `Africa/Khartoum` - Africa/Khartoum
     * * `Africa/Kigali` - Africa/Kigali
     * * `Africa/Kinshasa` - Africa/Kinshasa
     * * `Africa/Lagos` - Africa/Lagos
     * * `Africa/Libreville` - Africa/Libreville
     * * `Africa/Lome` - Africa/Lome
     * * `Africa/Luanda` - Africa/Luanda
     * * `Africa/Lubumbashi` - Africa/Lubumbashi
     * * `Africa/Lusaka` - Africa/Lusaka
     * * `Africa/Malabo` - Africa/Malabo
     * * `Africa/Maputo` - Africa/Maputo
     * * `Africa/Maseru` - Africa/Maseru
     * * `Africa/Mbabane` - Africa/Mbabane
     * * `Africa/Mogadishu` - Africa/Mogadishu
     * * `Africa/Monrovia` - Africa/Monrovia
     * * `Africa/Nairobi` - Africa/Nairobi
     * * `Africa/Ndjamena` - Africa/Ndjamena
     * * `Africa/Niamey` - Africa/Niamey
     * * `Africa/Nouakchott` - Africa/Nouakchott
     * * `Africa/Ouagadougou` - Africa/Ouagadougou
     * * `Africa/Porto-Novo` - Africa/Porto-Novo
     * * `Africa/Sao_Tome` - Africa/Sao_Tome
     * * `Africa/Timbuktu` - Africa/Timbuktu
     * * `Africa/Tripoli` - Africa/Tripoli
     * * `Africa/Tunis` - Africa/Tunis
     * * `Africa/Windhoek` - Africa/Windhoek
     * * `America/Adak` - America/Adak
     * * `America/Anchorage` - America/Anchorage
     * * `America/Anguilla` - America/Anguilla
     * * `America/Antigua` - America/Antigua
     * * `America/Araguaina` - America/Araguaina
     * * `America/Argentina/Buenos_Aires` - America/Argentina/Buenos_Aires
     * * `America/Argentina/Catamarca` - America/Argentina/Catamarca
     * * `America/Argentina/ComodRivadavia` - America/Argentina/ComodRivadavia
     * * `America/Argentina/Cordoba` - America/Argentina/Cordoba
     * * `America/Argentina/Jujuy` - America/Argentina/Jujuy
     * * `America/Argentina/La_Rioja` - America/Argentina/La_Rioja
     * * `America/Argentina/Mendoza` - America/Argentina/Mendoza
     * * `America/Argentina/Rio_Gallegos` - America/Argentina/Rio_Gallegos
     * * `America/Argentina/Salta` - America/Argentina/Salta
     * * `America/Argentina/San_Juan` - America/Argentina/San_Juan
     * * `America/Argentina/San_Luis` - America/Argentina/San_Luis
     * * `America/Argentina/Tucuman` - America/Argentina/Tucuman
     * * `America/Argentina/Ushuaia` - America/Argentina/Ushuaia
     * * `America/Aruba` - America/Aruba
     * * `America/Asuncion` - America/Asuncion
     * * `America/Atikokan` - America/Atikokan
     * * `America/Atka` - America/Atka
     * * `America/Bahia` - America/Bahia
     * * `America/Bahia_Banderas` - America/Bahia_Banderas
     * * `America/Barbados` - America/Barbados
     * * `America/Belem` - America/Belem
     * * `America/Belize` - America/Belize
     * * `America/Blanc-Sablon` - America/Blanc-Sablon
     * * `America/Boa_Vista` - America/Boa_Vista
     * * `America/Bogota` - America/Bogota
     * * `America/Boise` - America/Boise
     * * `America/Buenos_Aires` - America/Buenos_Aires
     * * `America/Cambridge_Bay` - America/Cambridge_Bay
     * * `America/Campo_Grande` - America/Campo_Grande
     * * `America/Cancun` - America/Cancun
     * * `America/Caracas` - America/Caracas
     * * `America/Catamarca` - America/Catamarca
     * * `America/Cayenne` - America/Cayenne
     * * `America/Cayman` - America/Cayman
     * * `America/Chicago` - America/Chicago
     * * `America/Chihuahua` - America/Chihuahua
     * * `America/Ciudad_Juarez` - America/Ciudad_Juarez
     * * `America/Coral_Harbour` - America/Coral_Harbour
     * * `America/Cordoba` - America/Cordoba
     * * `America/Costa_Rica` - America/Costa_Rica
     * * `America/Coyhaique` - America/Coyhaique
     * * `America/Creston` - America/Creston
     * * `America/Cuiaba` - America/Cuiaba
     * * `America/Curacao` - America/Curacao
     * * `America/Danmarkshavn` - America/Danmarkshavn
     * * `America/Dawson` - America/Dawson
     * * `America/Dawson_Creek` - America/Dawson_Creek
     * * `America/Denver` - America/Denver
     * * `America/Detroit` - America/Detroit
     * * `America/Dominica` - America/Dominica
     * * `America/Edmonton` - America/Edmonton
     * * `America/Eirunepe` - America/Eirunepe
     * * `America/El_Salvador` - America/El_Salvador
     * * `America/Ensenada` - America/Ensenada
     * * `America/Fort_Nelson` - America/Fort_Nelson
     * * `America/Fort_Wayne` - America/Fort_Wayne
     * * `America/Fortaleza` - America/Fortaleza
     * * `America/Glace_Bay` - America/Glace_Bay
     * * `America/Godthab` - America/Godthab
     * * `America/Goose_Bay` - America/Goose_Bay
     * * `America/Grand_Turk` - America/Grand_Turk
     * * `America/Grenada` - America/Grenada
     * * `America/Guadeloupe` - America/Guadeloupe
     * * `America/Guatemala` - America/Guatemala
     * * `America/Guayaquil` - America/Guayaquil
     * * `America/Guyana` - America/Guyana
     * * `America/Halifax` - America/Halifax
     * * `America/Havana` - America/Havana
     * * `America/Hermosillo` - America/Hermosillo
     * * `America/Indiana/Indianapolis` - America/Indiana/Indianapolis
     * * `America/Indiana/Knox` - America/Indiana/Knox
     * * `America/Indiana/Marengo` - America/Indiana/Marengo
     * * `America/Indiana/Petersburg` - America/Indiana/Petersburg
     * * `America/Indiana/Tell_City` - America/Indiana/Tell_City
     * * `America/Indiana/Vevay` - America/Indiana/Vevay
     * * `America/Indiana/Vincennes` - America/Indiana/Vincennes
     * * `America/Indiana/Winamac` - America/Indiana/Winamac
     * * `America/Indianapolis` - America/Indianapolis
     * * `America/Inuvik` - America/Inuvik
     * * `America/Iqaluit` - America/Iqaluit
     * * `America/Jamaica` - America/Jamaica
     * * `America/Jujuy` - America/Jujuy
     * * `America/Juneau` - America/Juneau
     * * `America/Kentucky/Louisville` - America/Kentucky/Louisville
     * * `America/Kentucky/Monticello` - America/Kentucky/Monticello
     * * `America/Knox_IN` - America/Knox_IN
     * * `America/Kralendijk` - America/Kralendijk
     * * `America/La_Paz` - America/La_Paz
     * * `America/Lima` - America/Lima
     * * `America/Los_Angeles` - America/Los_Angeles
     * * `America/Louisville` - America/Louisville
     * * `America/Lower_Princes` - America/Lower_Princes
     * * `America/Maceio` - America/Maceio
     * * `America/Managua` - America/Managua
     * * `America/Manaus` - America/Manaus
     * * `America/Marigot` - America/Marigot
     * * `America/Martinique` - America/Martinique
     * * `America/Matamoros` - America/Matamoros
     * * `America/Mazatlan` - America/Mazatlan
     * * `America/Mendoza` - America/Mendoza
     * * `America/Menominee` - America/Menominee
     * * `America/Merida` - America/Merida
     * * `America/Metlakatla` - America/Metlakatla
     * * `America/Mexico_City` - America/Mexico_City
     * * `America/Miquelon` - America/Miquelon
     * * `America/Moncton` - America/Moncton
     * * `America/Monterrey` - America/Monterrey
     * * `America/Montevideo` - America/Montevideo
     * * `America/Montreal` - America/Montreal
     * * `America/Montserrat` - America/Montserrat
     * * `America/Nassau` - America/Nassau
     * * `America/New_York` - America/New_York
     * * `America/Nipigon` - America/Nipigon
     * * `America/Nome` - America/Nome
     * * `America/Noronha` - America/Noronha
     * * `America/North_Dakota/Beulah` - America/North_Dakota/Beulah
     * * `America/North_Dakota/Center` - America/North_Dakota/Center
     * * `America/North_Dakota/New_Salem` - America/North_Dakota/New_Salem
     * * `America/Nuuk` - America/Nuuk
     * * `America/Ojinaga` - America/Ojinaga
     * * `America/Panama` - America/Panama
     * * `America/Pangnirtung` - America/Pangnirtung
     * * `America/Paramaribo` - America/Paramaribo
     * * `America/Phoenix` - America/Phoenix
     * * `America/Port-au-Prince` - America/Port-au-Prince
     * * `America/Port_of_Spain` - America/Port_of_Spain
     * * `America/Porto_Acre` - America/Porto_Acre
     * * `America/Porto_Velho` - America/Porto_Velho
     * * `America/Puerto_Rico` - America/Puerto_Rico
     * * `America/Punta_Arenas` - America/Punta_Arenas
     * * `America/Rainy_River` - America/Rainy_River
     * * `America/Rankin_Inlet` - America/Rankin_Inlet
     * * `America/Recife` - America/Recife
     * * `America/Regina` - America/Regina
     * * `America/Resolute` - America/Resolute
     * * `America/Rio_Branco` - America/Rio_Branco
     * * `America/Rosario` - America/Rosario
     * * `America/Santa_Isabel` - America/Santa_Isabel
     * * `America/Santarem` - America/Santarem
     * * `America/Santiago` - America/Santiago
     * * `America/Santo_Domingo` - America/Santo_Domingo
     * * `America/Sao_Paulo` - America/Sao_Paulo
     * * `America/Scoresbysund` - America/Scoresbysund
     * * `America/Shiprock` - America/Shiprock
     * * `America/Sitka` - America/Sitka
     * * `America/St_Barthelemy` - America/St_Barthelemy
     * * `America/St_Johns` - America/St_Johns
     * * `America/St_Kitts` - America/St_Kitts
     * * `America/St_Lucia` - America/St_Lucia
     * * `America/St_Thomas` - America/St_Thomas
     * * `America/St_Vincent` - America/St_Vincent
     * * `America/Swift_Current` - America/Swift_Current
     * * `America/Tegucigalpa` - America/Tegucigalpa
     * * `America/Thule` - America/Thule
     * * `America/Thunder_Bay` - America/Thunder_Bay
     * * `America/Tijuana` - America/Tijuana
     * * `America/Toronto` - America/Toronto
     * * `America/Tortola` - America/Tortola
     * * `America/Vancouver` - America/Vancouver
     * * `America/Virgin` - America/Virgin
     * * `America/Whitehorse` - America/Whitehorse
     * * `America/Winnipeg` - America/Winnipeg
     * * `America/Yakutat` - America/Yakutat
     * * `America/Yellowknife` - America/Yellowknife
     * * `Antarctica/Casey` - Antarctica/Casey
     * * `Antarctica/Davis` - Antarctica/Davis
     * * `Antarctica/DumontDUrville` - Antarctica/DumontDUrville
     * * `Antarctica/Macquarie` - Antarctica/Macquarie
     * * `Antarctica/Mawson` - Antarctica/Mawson
     * * `Antarctica/McMurdo` - Antarctica/McMurdo
     * * `Antarctica/Palmer` - Antarctica/Palmer
     * * `Antarctica/Rothera` - Antarctica/Rothera
     * * `Antarctica/South_Pole` - Antarctica/South_Pole
     * * `Antarctica/Syowa` - Antarctica/Syowa
     * * `Antarctica/Troll` - Antarctica/Troll
     * * `Antarctica/Vostok` - Antarctica/Vostok
     * * `Arctic/Longyearbyen` - Arctic/Longyearbyen
     * * `Asia/Aden` - Asia/Aden
     * * `Asia/Almaty` - Asia/Almaty
     * * `Asia/Amman` - Asia/Amman
     * * `Asia/Anadyr` - Asia/Anadyr
     * * `Asia/Aqtau` - Asia/Aqtau
     * * `Asia/Aqtobe` - Asia/Aqtobe
     * * `Asia/Ashgabat` - Asia/Ashgabat
     * * `Asia/Ashkhabad` - Asia/Ashkhabad
     * * `Asia/Atyrau` - Asia/Atyrau
     * * `Asia/Baghdad` - Asia/Baghdad
     * * `Asia/Bahrain` - Asia/Bahrain
     * * `Asia/Baku` - Asia/Baku
     * * `Asia/Bangkok` - Asia/Bangkok
     * * `Asia/Barnaul` - Asia/Barnaul
     * * `Asia/Beirut` - Asia/Beirut
     * * `Asia/Bishkek` - Asia/Bishkek
     * * `Asia/Brunei` - Asia/Brunei
     * * `Asia/Calcutta` - Asia/Calcutta
     * * `Asia/Chita` - Asia/Chita
     * * `Asia/Choibalsan` - Asia/Choibalsan
     * * `Asia/Chongqing` - Asia/Chongqing
     * * `Asia/Chungking` - Asia/Chungking
     * * `Asia/Colombo` - Asia/Colombo
     * * `Asia/Dacca` - Asia/Dacca
     * * `Asia/Damascus` - Asia/Damascus
     * * `Asia/Dhaka` - Asia/Dhaka
     * * `Asia/Dili` - Asia/Dili
     * * `Asia/Dubai` - Asia/Dubai
     * * `Asia/Dushanbe` - Asia/Dushanbe
     * * `Asia/Famagusta` - Asia/Famagusta
     * * `Asia/Gaza` - Asia/Gaza
     * * `Asia/Harbin` - Asia/Harbin
     * * `Asia/Hebron` - Asia/Hebron
     * * `Asia/Ho_Chi_Minh` - Asia/Ho_Chi_Minh
     * * `Asia/Hong_Kong` - Asia/Hong_Kong
     * * `Asia/Hovd` - Asia/Hovd
     * * `Asia/Irkutsk` - Asia/Irkutsk
     * * `Asia/Istanbul` - Asia/Istanbul
     * * `Asia/Jakarta` - Asia/Jakarta
     * * `Asia/Jayapura` - Asia/Jayapura
     * * `Asia/Jerusalem` - Asia/Jerusalem
     * * `Asia/Kabul` - Asia/Kabul
     * * `Asia/Kamchatka` - Asia/Kamchatka
     * * `Asia/Karachi` - Asia/Karachi
     * * `Asia/Kashgar` - Asia/Kashgar
     * * `Asia/Kathmandu` - Asia/Kathmandu
     * * `Asia/Katmandu` - Asia/Katmandu
     * * `Asia/Khandyga` - Asia/Khandyga
     * * `Asia/Kolkata` - Asia/Kolkata
     * * `Asia/Krasnoyarsk` - Asia/Krasnoyarsk
     * * `Asia/Kuala_Lumpur` - Asia/Kuala_Lumpur
     * * `Asia/Kuching` - Asia/Kuching
     * * `Asia/Kuwait` - Asia/Kuwait
     * * `Asia/Macao` - Asia/Macao
     * * `Asia/Macau` - Asia/Macau
     * * `Asia/Magadan` - Asia/Magadan
     * * `Asia/Makassar` - Asia/Makassar
     * * `Asia/Manila` - Asia/Manila
     * * `Asia/Muscat` - Asia/Muscat
     * * `Asia/Nicosia` - Asia/Nicosia
     * * `Asia/Novokuznetsk` - Asia/Novokuznetsk
     * * `Asia/Novosibirsk` - Asia/Novosibirsk
     * * `Asia/Omsk` - Asia/Omsk
     * * `Asia/Oral` - Asia/Oral
     * * `Asia/Phnom_Penh` - Asia/Phnom_Penh
     * * `Asia/Pontianak` - Asia/Pontianak
     * * `Asia/Pyongyang` - Asia/Pyongyang
     * * `Asia/Qatar` - Asia/Qatar
     * * `Asia/Qostanay` - Asia/Qostanay
     * * `Asia/Qyzylorda` - Asia/Qyzylorda
     * * `Asia/Rangoon` - Asia/Rangoon
     * * `Asia/Riyadh` - Asia/Riyadh
     * * `Asia/Saigon` - Asia/Saigon
     * * `Asia/Sakhalin` - Asia/Sakhalin
     * * `Asia/Samarkand` - Asia/Samarkand
     * * `Asia/Seoul` - Asia/Seoul
     * * `Asia/Shanghai` - Asia/Shanghai
     * * `Asia/Singapore` - Asia/Singapore
     * * `Asia/Srednekolymsk` - Asia/Srednekolymsk
     * * `Asia/Taipei` - Asia/Taipei
     * * `Asia/Tashkent` - Asia/Tashkent
     * * `Asia/Tbilisi` - Asia/Tbilisi
     * * `Asia/Tehran` - Asia/Tehran
     * * `Asia/Tel_Aviv` - Asia/Tel_Aviv
     * * `Asia/Thimbu` - Asia/Thimbu
     * * `Asia/Thimphu` - Asia/Thimphu
     * * `Asia/Tokyo` - Asia/Tokyo
     * * `Asia/Tomsk` - Asia/Tomsk
     * * `Asia/Ujung_Pandang` - Asia/Ujung_Pandang
     * * `Asia/Ulaanbaatar` - Asia/Ulaanbaatar
     * * `Asia/Ulan_Bator` - Asia/Ulan_Bator
     * * `Asia/Urumqi` - Asia/Urumqi
     * * `Asia/Ust-Nera` - Asia/Ust-Nera
     * * `Asia/Vientiane` - Asia/Vientiane
     * * `Asia/Vladivostok` - Asia/Vladivostok
     * * `Asia/Yakutsk` - Asia/Yakutsk
     * * `Asia/Yangon` - Asia/Yangon
     * * `Asia/Yekaterinburg` - Asia/Yekaterinburg
     * * `Asia/Yerevan` - Asia/Yerevan
     * * `Atlantic/Azores` - Atlantic/Azores
     * * `Atlantic/Bermuda` - Atlantic/Bermuda
     * * `Atlantic/Canary` - Atlantic/Canary
     * * `Atlantic/Cape_Verde` - Atlantic/Cape_Verde
     * * `Atlantic/Faeroe` - Atlantic/Faeroe
     * * `Atlantic/Faroe` - Atlantic/Faroe
     * * `Atlantic/Jan_Mayen` - Atlantic/Jan_Mayen
     * * `Atlantic/Madeira` - Atlantic/Madeira
     * * `Atlantic/Reykjavik` - Atlantic/Reykjavik
     * * `Atlantic/South_Georgia` - Atlantic/South_Georgia
     * * `Atlantic/St_Helena` - Atlantic/St_Helena
     * * `Atlantic/Stanley` - Atlantic/Stanley
     * * `Australia/ACT` - Australia/ACT
     * * `Australia/Adelaide` - Australia/Adelaide
     * * `Australia/Brisbane` - Australia/Brisbane
     * * `Australia/Broken_Hill` - Australia/Broken_Hill
     * * `Australia/Canberra` - Australia/Canberra
     * * `Australia/Currie` - Australia/Currie
     * * `Australia/Darwin` - Australia/Darwin
     * * `Australia/Eucla` - Australia/Eucla
     * * `Australia/Hobart` - Australia/Hobart
     * * `Australia/LHI` - Australia/LHI
     * * `Australia/Lindeman` - Australia/Lindeman
     * * `Australia/Lord_Howe` - Australia/Lord_Howe
     * * `Australia/Melbourne` - Australia/Melbourne
     * * `Australia/NSW` - Australia/NSW
     * * `Australia/North` - Australia/North
     * * `Australia/Perth` - Australia/Perth
     * * `Australia/Queensland` - Australia/Queensland
     * * `Australia/South` - Australia/South
     * * `Australia/Sydney` - Australia/Sydney
     * * `Australia/Tasmania` - Australia/Tasmania
     * * `Australia/Victoria` - Australia/Victoria
     * * `Australia/West` - Australia/West
     * * `Australia/Yancowinna` - Australia/Yancowinna
     * * `Brazil/Acre` - Brazil/Acre
     * * `Brazil/DeNoronha` - Brazil/DeNoronha
     * * `Brazil/East` - Brazil/East
     * * `Brazil/West` - Brazil/West
     * * `CET` - CET
     * * `CST6CDT` - CST6CDT
     * * `Canada/Atlantic` - Canada/Atlantic
     * * `Canada/Central` - Canada/Central
     * * `Canada/Eastern` - Canada/Eastern
     * * `Canada/Mountain` - Canada/Mountain
     * * `Canada/Newfoundland` - Canada/Newfoundland
     * * `Canada/Pacific` - Canada/Pacific
     * * `Canada/Saskatchewan` - Canada/Saskatchewan
     * * `Canada/Yukon` - Canada/Yukon
     * * `Chile/Continental` - Chile/Continental
     * * `Chile/EasterIsland` - Chile/EasterIsland
     * * `Cuba` - Cuba
     * * `EET` - EET
     * * `EST` - EST
     * * `EST5EDT` - EST5EDT
     * * `Egypt` - Egypt
     * * `Eire` - Eire
     * * `Etc/GMT` - Etc/GMT
     * * `Etc/GMT+0` - Etc/GMT+0
     * * `Etc/GMT+1` - Etc/GMT+1
     * * `Etc/GMT+10` - Etc/GMT+10
     * * `Etc/GMT+11` - Etc/GMT+11
     * * `Etc/GMT+12` - Etc/GMT+12
     * * `Etc/GMT+2` - Etc/GMT+2
     * * `Etc/GMT+3` - Etc/GMT+3
     * * `Etc/GMT+4` - Etc/GMT+4
     * * `Etc/GMT+5` - Etc/GMT+5
     * * `Etc/GMT+6` - Etc/GMT+6
     * * `Etc/GMT+7` - Etc/GMT+7
     * * `Etc/GMT+8` - Etc/GMT+8
     * * `Etc/GMT+9` - Etc/GMT+9
     * * `Etc/GMT-0` - Etc/GMT-0
     * * `Etc/GMT-1` - Etc/GMT-1
     * * `Etc/GMT-10` - Etc/GMT-10
     * * `Etc/GMT-11` - Etc/GMT-11
     * * `Etc/GMT-12` - Etc/GMT-12
     * * `Etc/GMT-13` - Etc/GMT-13
     * * `Etc/GMT-14` - Etc/GMT-14
     * * `Etc/GMT-2` - Etc/GMT-2
     * * `Etc/GMT-3` - Etc/GMT-3
     * * `Etc/GMT-4` - Etc/GMT-4
     * * `Etc/GMT-5` - Etc/GMT-5
     * * `Etc/GMT-6` - Etc/GMT-6
     * * `Etc/GMT-7` - Etc/GMT-7
     * * `Etc/GMT-8` - Etc/GMT-8
     * * `Etc/GMT-9` - Etc/GMT-9
     * * `Etc/GMT0` - Etc/GMT0
     * * `Etc/Greenwich` - Etc/Greenwich
     * * `Etc/UCT` - Etc/UCT
     * * `Etc/UTC` - Etc/UTC
     * * `Etc/Universal` - Etc/Universal
     * * `Etc/Zulu` - Etc/Zulu
     * * `Europe/Amsterdam` - Europe/Amsterdam
     * * `Europe/Andorra` - Europe/Andorra
     * * `Europe/Astrakhan` - Europe/Astrakhan
     * * `Europe/Athens` - Europe/Athens
     * * `Europe/Belfast` - Europe/Belfast
     * * `Europe/Belgrade` - Europe/Belgrade
     * * `Europe/Berlin` - Europe/Berlin
     * * `Europe/Bratislava` - Europe/Bratislava
     * * `Europe/Brussels` - Europe/Brussels
     * * `Europe/Bucharest` - Europe/Bucharest
     * * `Europe/Budapest` - Europe/Budapest
     * * `Europe/Busingen` - Europe/Busingen
     * * `Europe/Chisinau` - Europe/Chisinau
     * * `Europe/Copenhagen` - Europe/Copenhagen
     * * `Europe/Dublin` - Europe/Dublin
     * * `Europe/Gibraltar` - Europe/Gibraltar
     * * `Europe/Guernsey` - Europe/Guernsey
     * * `Europe/Helsinki` - Europe/Helsinki
     * * `Europe/Isle_of_Man` - Europe/Isle_of_Man
     * * `Europe/Istanbul` - Europe/Istanbul
     * * `Europe/Jersey` - Europe/Jersey
     * * `Europe/Kaliningrad` - Europe/Kaliningrad
     * * `Europe/Kiev` - Europe/Kiev
     * * `Europe/Kirov` - Europe/Kirov
     * * `Europe/Kyiv` - Europe/Kyiv
     * * `Europe/Lisbon` - Europe/Lisbon
     * * `Europe/Ljubljana` - Europe/Ljubljana
     * * `Europe/London` - Europe/London
     * * `Europe/Luxembourg` - Europe/Luxembourg
     * * `Europe/Madrid` - Europe/Madrid
     * * `Europe/Malta` - Europe/Malta
     * * `Europe/Mariehamn` - Europe/Mariehamn
     * * `Europe/Minsk` - Europe/Minsk
     * * `Europe/Monaco` - Europe/Monaco
     * * `Europe/Moscow` - Europe/Moscow
     * * `Europe/Nicosia` - Europe/Nicosia
     * * `Europe/Oslo` - Europe/Oslo
     * * `Europe/Paris` - Europe/Paris
     * * `Europe/Podgorica` - Europe/Podgorica
     * * `Europe/Prague` - Europe/Prague
     * * `Europe/Riga` - Europe/Riga
     * * `Europe/Rome` - Europe/Rome
     * * `Europe/Samara` - Europe/Samara
     * * `Europe/San_Marino` - Europe/San_Marino
     * * `Europe/Sarajevo` - Europe/Sarajevo
     * * `Europe/Saratov` - Europe/Saratov
     * * `Europe/Simferopol` - Europe/Simferopol
     * * `Europe/Skopje` - Europe/Skopje
     * * `Europe/Sofia` - Europe/Sofia
     * * `Europe/Stockholm` - Europe/Stockholm
     * * `Europe/Tallinn` - Europe/Tallinn
     * * `Europe/Tirane` - Europe/Tirane
     * * `Europe/Tiraspol` - Europe/Tiraspol
     * * `Europe/Ulyanovsk` - Europe/Ulyanovsk
     * * `Europe/Uzhgorod` - Europe/Uzhgorod
     * * `Europe/Vaduz` - Europe/Vaduz
     * * `Europe/Vatican` - Europe/Vatican
     * * `Europe/Vienna` - Europe/Vienna
     * * `Europe/Vilnius` - Europe/Vilnius
     * * `Europe/Volgograd` - Europe/Volgograd
     * * `Europe/Warsaw` - Europe/Warsaw
     * * `Europe/Zagreb` - Europe/Zagreb
     * * `Europe/Zaporozhye` - Europe/Zaporozhye
     * * `Europe/Zurich` - Europe/Zurich
     * * `GB` - GB
     * * `GB-Eire` - GB-Eire
     * * `GMT` - GMT
     * * `GMT+0` - GMT+0
     * * `GMT-0` - GMT-0
     * * `GMT0` - GMT0
     * * `Greenwich` - Greenwich
     * * `HST` - HST
     * * `Hongkong` - Hongkong
     * * `Iceland` - Iceland
     * * `Indian/Antananarivo` - Indian/Antananarivo
     * * `Indian/Chagos` - Indian/Chagos
     * * `Indian/Christmas` - Indian/Christmas
     * * `Indian/Cocos` - Indian/Cocos
     * * `Indian/Comoro` - Indian/Comoro
     * * `Indian/Kerguelen` - Indian/Kerguelen
     * * `Indian/Mahe` - Indian/Mahe
     * * `Indian/Maldives` - Indian/Maldives
     * * `Indian/Mauritius` - Indian/Mauritius
     * * `Indian/Mayotte` - Indian/Mayotte
     * * `Indian/Reunion` - Indian/Reunion
     * * `Iran` - Iran
     * * `Israel` - Israel
     * * `Jamaica` - Jamaica
     * * `Japan` - Japan
     * * `Kwajalein` - Kwajalein
     * * `Libya` - Libya
     * * `MET` - MET
     * * `MST` - MST
     * * `MST7MDT` - MST7MDT
     * * `Mexico/BajaNorte` - Mexico/BajaNorte
     * * `Mexico/BajaSur` - Mexico/BajaSur
     * * `Mexico/General` - Mexico/General
     * * `NZ` - NZ
     * * `NZ-CHAT` - NZ-CHAT
     * * `Navajo` - Navajo
     * * `PRC` - PRC
     * * `PST8PDT` - PST8PDT
     * * `Pacific/Apia` - Pacific/Apia
     * * `Pacific/Auckland` - Pacific/Auckland
     * * `Pacific/Bougainville` - Pacific/Bougainville
     * * `Pacific/Chatham` - Pacific/Chatham
     * * `Pacific/Chuuk` - Pacific/Chuuk
     * * `Pacific/Easter` - Pacific/Easter
     * * `Pacific/Efate` - Pacific/Efate
     * * `Pacific/Enderbury` - Pacific/Enderbury
     * * `Pacific/Fakaofo` - Pacific/Fakaofo
     * * `Pacific/Fiji` - Pacific/Fiji
     * * `Pacific/Funafuti` - Pacific/Funafuti
     * * `Pacific/Galapagos` - Pacific/Galapagos
     * * `Pacific/Gambier` - Pacific/Gambier
     * * `Pacific/Guadalcanal` - Pacific/Guadalcanal
     * * `Pacific/Guam` - Pacific/Guam
     * * `Pacific/Honolulu` - Pacific/Honolulu
     * * `Pacific/Johnston` - Pacific/Johnston
     * * `Pacific/Kanton` - Pacific/Kanton
     * * `Pacific/Kiritimati` - Pacific/Kiritimati
     * * `Pacific/Kosrae` - Pacific/Kosrae
     * * `Pacific/Kwajalein` - Pacific/Kwajalein
     * * `Pacific/Majuro` - Pacific/Majuro
     * * `Pacific/Marquesas` - Pacific/Marquesas
     * * `Pacific/Midway` - Pacific/Midway
     * * `Pacific/Nauru` - Pacific/Nauru
     * * `Pacific/Niue` - Pacific/Niue
     * * `Pacific/Norfolk` - Pacific/Norfolk
     * * `Pacific/Noumea` - Pacific/Noumea
     * * `Pacific/Pago_Pago` - Pacific/Pago_Pago
     * * `Pacific/Palau` - Pacific/Palau
     * * `Pacific/Pitcairn` - Pacific/Pitcairn
     * * `Pacific/Pohnpei` - Pacific/Pohnpei
     * * `Pacific/Ponape` - Pacific/Ponape
     * * `Pacific/Port_Moresby` - Pacific/Port_Moresby
     * * `Pacific/Rarotonga` - Pacific/Rarotonga
     * * `Pacific/Saipan` - Pacific/Saipan
     * * `Pacific/Samoa` - Pacific/Samoa
     * * `Pacific/Tahiti` - Pacific/Tahiti
     * * `Pacific/Tarawa` - Pacific/Tarawa
     * * `Pacific/Tongatapu` - Pacific/Tongatapu
     * * `Pacific/Truk` - Pacific/Truk
     * * `Pacific/Wake` - Pacific/Wake
     * * `Pacific/Wallis` - Pacific/Wallis
     * * `Pacific/Yap` - Pacific/Yap
     * * `Poland` - Poland
     * * `Portugal` - Portugal
     * * `ROC` - ROC
     * * `ROK` - ROK
     * * `Singapore` - Singapore
     * * `Turkey` - Turkey
     * * `UCT` - UCT
     * * `US/Alaska` - US/Alaska
     * * `US/Aleutian` - US/Aleutian
     * * `US/Arizona` - US/Arizona
     * * `US/Central` - US/Central
     * * `US/East-Indiana` - US/East-Indiana
     * * `US/Eastern` - US/Eastern
     * * `US/Hawaii` - US/Hawaii
     * * `US/Indiana-Starke` - US/Indiana-Starke
     * * `US/Michigan` - US/Michigan
     * * `US/Mountain` - US/Mountain
     * * `US/Pacific` - US/Pacific
     * * `US/Samoa` - US/Samoa
     * * `UTC` - UTC
     * * `Universal` - Universal
     * * `W-SU` - W-SU
     * * `WET` - WET
     * * `Zulu` - Zulu */
    timezone?: string | null
    /**
     * Day-of-week offset for weekly intervals (0=Sunday, 6=Saturday). Only valid when interval is 'week'.
     * @minimum 0
     * @maximum 6
     * @nullable
     */
    offset_day?: number | null
    /**
     * Hour-of-day offset (0-23) for daily and weekly intervals. Only valid when interval is 'day' or 'week'.
     * @minimum 0
     * @maximum 23
     * @nullable
     */
    offset_hour?: number | null
}

export interface PaginatedBatchExportListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: BatchExportApi[]
}

export type DatabricksDestinationRequestApiType =
    (typeof DatabricksDestinationRequestApiType)[keyof typeof DatabricksDestinationRequestApiType]

export const DatabricksDestinationRequestApiType = {
    Databricks: 'Databricks',
} as const

/**
 * Request shape for creating or updating a Databricks batch-export destination.
 */
export interface DatabricksDestinationRequestApi {
    type: DatabricksDestinationRequestApiType
    /** ID of a databricks-kind Integration. Use the integrations-list MCP tool to find one. */
    integration_id: number
    config: DatabricksDestinationConfigApi
}

export type AzureBlobDestinationRequestApiType =
    (typeof AzureBlobDestinationRequestApiType)[keyof typeof AzureBlobDestinationRequestApiType]

export const AzureBlobDestinationRequestApiType = {
    AzureBlob: 'AzureBlob',
} as const

/**
 * Request shape for creating or updating an Azure Blob Storage batch-export destination.
 */
export interface AzureBlobDestinationRequestApi {
    type: AzureBlobDestinationRequestApiType
    /** ID of an azure-blob-kind Integration. Use the integrations-list MCP tool to find one. */
    integration_id: number
    config: AzureBlobDestinationConfigApi
}

export type BigQueryDestinationRequestApiType =
    (typeof BigQueryDestinationRequestApiType)[keyof typeof BigQueryDestinationRequestApiType]

export const BigQueryDestinationRequestApiType = {
    BigQuery: 'BigQuery',
} as const

/**
 * Request shape for creating or updating a BigQuery batch-export destination.
 */
export interface BigQueryDestinationRequestApi {
    type: BigQueryDestinationRequestApiType
    /** ID of a google-cloud-service-account-kind Integration. Use the integrations-list MCP tool to find one. */
    integration_id: number
    config: BigQueryDestinationConfigApi
}

export type PostgresDestinationRequestApiType =
    (typeof PostgresDestinationRequestApiType)[keyof typeof PostgresDestinationRequestApiType]

export const PostgresDestinationRequestApiType = {
    Postgres: 'Postgres',
} as const

/**
 * Request shape for creating or updating a PostgreSQL batch-export destination.
 */
export interface PostgresDestinationRequestApi {
    type: PostgresDestinationRequestApiType
    /** ID of a postgresql-kind Integration providing connection credentials. Required when creating a batch export. Use the integrations-list MCP tool to find one. */
    integration_id: number
    config: PostgresDestinationConfigApi
}

export type AwsS3DestinationRequestApiType =
    (typeof AwsS3DestinationRequestApiType)[keyof typeof AwsS3DestinationRequestApiType]

export const AwsS3DestinationRequestApiType = {
    AwsS3: 'AwsS3',
} as const

/**
 * Request shape for creating or updating an AWS S3 batch-export destination.
 */
export interface AwsS3DestinationRequestApi {
    type: AwsS3DestinationRequestApiType
    /** ID of an aws-s3-kind Integration providing AWS credentials. Use the integrations-list MCP tool to find one. */
    integration_id: number
    config: AwsS3DestinationConfigApi
}

export type S3CompatibleDestinationRequestApiType =
    (typeof S3CompatibleDestinationRequestApiType)[keyof typeof S3CompatibleDestinationRequestApiType]

export const S3CompatibleDestinationRequestApiType = {
    S3Compatible: 'S3Compatible',
} as const

/**
 * Request shape for creating or updating an S3-compatible batch-export destination.
 */
export interface S3CompatibleDestinationRequestApi {
    type: S3CompatibleDestinationRequestApiType
    /** ID of an s3-compatible-kind Integration providing credentials and the provider endpoint URL. Use the integrations-list MCP tool to find one. */
    integration_id: number
    config: S3CompatibleDestinationConfigApi
}

export type SnowflakeDestinationRequestApiType =
    (typeof SnowflakeDestinationRequestApiType)[keyof typeof SnowflakeDestinationRequestApiType]

export const SnowflakeDestinationRequestApiType = {
    Snowflake: 'Snowflake',
} as const

/**
 * Request shape for creating or updating a Snowflake batch-export destination.
 */
export interface SnowflakeDestinationRequestApi {
    type: SnowflakeDestinationRequestApiType
    /** ID of a snowflake-kind Integration providing the account, user and credentials. Use the integrations-list MCP tool to find one. */
    integration_id: number
    config: SnowflakeDestinationConfigApi
}

export type RedshiftDestinationRequestApiType =
    (typeof RedshiftDestinationRequestApiType)[keyof typeof RedshiftDestinationRequestApiType]

export const RedshiftDestinationRequestApiType = {
    Redshift: 'Redshift',
} as const

/**
 * Request shape for creating or updating a Redshift batch-export destination.
 */
export interface RedshiftDestinationRequestApi {
    type: RedshiftDestinationRequestApiType
    /** ID of an aws-redshift-kind Integration providing connection credentials. Use the integrations-list MCP tool to find one. */
    integration_id: number
    config: RedshiftDestinationConfigApi
}

export type BatchExportDestinationRequestApi =
    | DatabricksDestinationRequestApi
    | AzureBlobDestinationRequestApi
    | BigQueryDestinationRequestApi
    | PostgresDestinationRequestApi
    | AwsS3DestinationRequestApi
    | S3CompatibleDestinationRequestApi
    | SnowflakeDestinationRequestApi
    | RedshiftDestinationRequestApi

/**
 * Request body for create/partial_update on BatchExportViewSet.
 *
 * Mirrors the writeable fields of `BatchExportSerializer` but uses a polymorphic
 * `destination` schema so integration_id is marked required on the types that need
 * it. Responses continue to use `BatchExportSerializer`.
 */
export interface BatchExportRequestApi {
    /** Human-readable name for the batch export. */
    name: string
    /** Which data model to export: events, persons, sessions, or hogql. The hogql model exports the results of hogql_query.
     *
     * * `events` - Events
     * * `persons` - Persons
     * * `sessions` - Sessions
     * * `hogql` - Hogql */
    model?: BatchExportModelEnumApi
    /** Destination configuration. Required integration_id is enforced per destination type. */
    destination: BatchExportDestinationRequestApi
    /** How often the batch export should run.
     *
     * * `hour` - hour
     * * `day` - day
     * * `week` - week
     * * `every 5 minutes` - every 5 minutes
     * * `every 15 minutes` - every 15 minutes */
    interval: BatchExportIntervalEnumApi
    /** Whether the batch export is paused. */
    paused?: boolean
    /**
     * HogQL SELECT query. With model 'hogql', its results are the data exported by every run. The query may reference the {data_interval_start} and {data_interval_end} placeholders, replaced with each run's data interval bounds, for example: WHERE timestamp >= {data_interval_start} AND timestamp < {data_interval_end}. Without them every run exports all rows the query returns. Required when model is 'hogql'.
     * @nullable
     */
    hogql_query?: string | null
    /** HogQL modifiers to use when the query runs, as an object keyed by modifier name, for example {"convertToProjectTimezone": true}. Only supported when 'model' is 'hogql'. Each modifier set here overrides the project modifier with the same name, and the project modifiers apply to all others. If neither sets convertToProjectTimezone, it defaults to false, so timestamps are exported in UTC. Set it to true to export timestamps in the project timezone instead. Unknown modifier names are rejected. On update, the object replaces the modifiers stored on the export, so include every modifier to keep, or send null to remove them all. */
    hogql_modifiers?: HogQLQueryModifiersApi | null
    /**
     * The column or columns in the provided HogQL query that make up the primary key for a HogQL-backed batch export. Required if incremental mode is 'MERGE'
     * @nullable
     */
    primary_key?: string[] | null
    /**
     * The column or columns in the provided HogQL query that make up the version key for a HogQL-backed batch export.
     * @nullable
     */
    version_key?: string[] | null
    /** How this batch export handles incremental updates.
     *
     * * `APPEND` - Append
     * * `MERGE` - Merge */
    incremental_mode?: IncrementalModeEnumApi
    /** Optional list of property filters to restrict which events are exported. Each filter is a serialized HogQL property filter object with a 'type' of one of: 'event', 'hogql', 'person' (e.g. {"key": "$browser", "operator": "exact", "type": "event", "value": ["Firefox"]}). */
    filters?: unknown
    /**
     * IANA timezone name (e.g. 'America/New_York', 'Europe/London', 'UTC') controlling daily and weekly interval boundaries.
     * @nullable
     */
    timezone?: string | null
    /**
     * Day-of-week offset for weekly intervals (0=Sunday, 6=Saturday).
     * @minimum 0
     * @maximum 6
     * @nullable
     */
    offset_day?: number | null
    /**
     * Hour-of-day offset (0-23) for daily and weekly intervals.
     * @minimum 0
     * @maximum 23
     * @nullable
     */
    offset_hour?: number | null
}

/**
 * * `Cancelled` - Cancelled
 * * `Completed` - Completed
 * * `ContinuedAsNew` - Continued As New
 * * `Failed` - Failed
 * * `FailedRetryable` - Failed Retryable
 * * `Terminated` - Terminated
 * * `TimedOut` - Timedout
 * * `Running` - Running
 * * `Starting` - Starting
 */
export type BatchExportBackfillStatusEnumApi =
    (typeof BatchExportBackfillStatusEnumApi)[keyof typeof BatchExportBackfillStatusEnumApi]

export const BatchExportBackfillStatusEnumApi = {
    Cancelled: 'Cancelled',
    Completed: 'Completed',
    ContinuedAsNew: 'ContinuedAsNew',
    Failed: 'Failed',
    FailedRetryable: 'FailedRetryable',
    Terminated: 'Terminated',
    TimedOut: 'TimedOut',
    Running: 'Running',
    Starting: 'Starting',
} as const

/**
 * @nullable
 */
export type BatchExportBackfillApiProgress = {
    /** @nullable */
    readonly total_runs?: number | null
    /** @nullable */
    readonly finished_runs?: number | null
    /** @nullable */
    readonly progress?: number | null
} | null

export interface BatchExportBackfillApi {
    readonly id: string
    /** @nullable */
    readonly progress: BatchExportBackfillApiProgress
    /**
     * The start of the data interval.
     * @nullable
     */
    start_at?: string | null
    /**
     * The end of the data interval.
     * @nullable
     */
    end_at?: string | null
    /** The status of this backfill.
     *
     * * `Cancelled` - Cancelled
     * * `Completed` - Completed
     * * `ContinuedAsNew` - Continued As New
     * * `Failed` - Failed
     * * `FailedRetryable` - Failed Retryable
     * * `Terminated` - Terminated
     * * `TimedOut` - Timedout
     * * `Running` - Running
     * * `Starting` - Starting */
    status: BatchExportBackfillStatusEnumApi
    /** The timestamp at which this BatchExportBackfill was created. */
    readonly created_at: string
    /**
     * The timestamp at which this BatchExportBackfill finished, successfully or not.
     * @nullable
     */
    finished_at?: string | null
    /** The timestamp at which this BatchExportBackfill was last updated. */
    readonly last_updated_at: string
    /**
     * The total number of records to export. Initially estimated, updated with actual count after completion.
     * @minimum -2147483648
     * @maximum 2147483647
     * @nullable
     */
    total_records_count?: number | null
    /**
     * The actual start time after adjustment for earliest available data. May differ from start_at if user requested a date before data exists.
     * @nullable
     */
    adjusted_start_at?: string | null
    /** The team this belongs to. */
    team: number
    /** The BatchExport this backfill belongs to. */
    batch_export: string
}

export interface PaginatedBatchExportBackfillListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: BatchExportBackfillApi[]
}

export interface PaginatedBatchExportRunListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: BatchExportRunApi[]
}

/**
 * Request body for create/partial_update on BatchExportViewSet.
 *
 * Mirrors the writeable fields of `BatchExportSerializer` but uses a polymorphic
 * `destination` schema so integration_id is marked required on the types that need
 * it. Responses continue to use `BatchExportSerializer`.
 */
export interface PatchedBatchExportRequestApi {
    /** Human-readable name for the batch export. */
    name?: string
    /** Which data model to export: events, persons, sessions, or hogql. The hogql model exports the results of hogql_query.
     *
     * * `events` - Events
     * * `persons` - Persons
     * * `sessions` - Sessions
     * * `hogql` - Hogql */
    model?: BatchExportModelEnumApi
    /** Destination configuration. Required integration_id is enforced per destination type. */
    destination?: BatchExportDestinationRequestApi
    /** How often the batch export should run.
     *
     * * `hour` - hour
     * * `day` - day
     * * `week` - week
     * * `every 5 minutes` - every 5 minutes
     * * `every 15 minutes` - every 15 minutes */
    interval?: BatchExportIntervalEnumApi
    /** Whether the batch export is paused. */
    paused?: boolean
    /**
     * HogQL SELECT query. With model 'hogql', its results are the data exported by every run. The query may reference the {data_interval_start} and {data_interval_end} placeholders, replaced with each run's data interval bounds, for example: WHERE timestamp >= {data_interval_start} AND timestamp < {data_interval_end}. Without them every run exports all rows the query returns. Required when model is 'hogql'.
     * @nullable
     */
    hogql_query?: string | null
    /** HogQL modifiers to use when the query runs, as an object keyed by modifier name, for example {"convertToProjectTimezone": true}. Only supported when 'model' is 'hogql'. Each modifier set here overrides the project modifier with the same name, and the project modifiers apply to all others. If neither sets convertToProjectTimezone, it defaults to false, so timestamps are exported in UTC. Set it to true to export timestamps in the project timezone instead. Unknown modifier names are rejected. On update, the object replaces the modifiers stored on the export, so include every modifier to keep, or send null to remove them all. */
    hogql_modifiers?: HogQLQueryModifiersApi | null
    /**
     * The column or columns in the provided HogQL query that make up the primary key for a HogQL-backed batch export. Required if incremental mode is 'MERGE'
     * @nullable
     */
    primary_key?: string[] | null
    /**
     * The column or columns in the provided HogQL query that make up the version key for a HogQL-backed batch export.
     * @nullable
     */
    version_key?: string[] | null
    /** How this batch export handles incremental updates.
     *
     * * `APPEND` - Append
     * * `MERGE` - Merge */
    incremental_mode?: IncrementalModeEnumApi
    /** Optional list of property filters to restrict which events are exported. Each filter is a serialized HogQL property filter object with a 'type' of one of: 'event', 'hogql', 'person' (e.g. {"key": "$browser", "operator": "exact", "type": "event", "value": ["Firefox"]}). */
    filters?: unknown
    /**
     * IANA timezone name (e.g. 'America/New_York', 'Europe/London', 'UTC') controlling daily and weekly interval boundaries.
     * @nullable
     */
    timezone?: string | null
    /**
     * Day-of-week offset for weekly intervals (0=Sunday, 6=Saturday).
     * @minimum 0
     * @maximum 6
     * @nullable
     */
    offset_day?: number | null
    /**
     * Hour-of-day offset (0-23) for daily and weekly intervals.
     * @minimum 0
     * @maximum 23
     * @nullable
     */
    offset_hour?: number | null
}

export interface BatchExportUnpauseRequestApi {
    /** Whether to backfill the runs that the batch export missed while it was paused. */
    backfill?: boolean
}

/**
 * Typed output for view set `list`.
 */
export interface ListOutputApi {
    /** ID of the file download batch export run. */
    id: string
    /** Current status of the file download batch export run.
     *
     * * `Cancelled` - Cancelled
     * * `Completed` - Completed
     * * `ContinuedAsNew` - Continued As New
     * * `Failed` - Failed
     * * `FailedRetryable` - Failed Retryable
     * * `FailedBilling` - Failed Billing
     * * `Terminated` - Terminated
     * * `TimedOut` - Timedout
     * * `Running` - Running
     * * `Starting` - Starting */
    status: BatchExportRunStatusEnumApi
    /** When the file download batch export run was created. */
    created_at: string
}

export interface PaginatedListOutputListApi {
    count: number
    /** @nullable */
    next?: string | null
    /** @nullable */
    previous?: string | null
    results: ListOutputApi[]
}

/**
 * Typed configuration for a FileDownload batch-export destination.
 */
export interface FileDownloadDestinationFileConfigApi {
    /** File format
     *
     * * `Parquet` - Parquet
     * * `JSONLines` - JSONLines */
    format?: FileFormatEnumApi
    /** Compress the file with a supported compression format
     *
     * * `zstd` - zstd
     * * `gzip` - gzip
     * * `brotli` - brotli
     * * `lz4` - lz4
     * * `snappy` - snappy */
    compression?: CompressionEnumApi | null
    /**
     * Split the download into files of about this size in MiB. A file can go a little over. Set it to null or 0 to write a single file of any size.
     * @minimum 0
     * @nullable
     */
    max_size_mb?: number | null
}

export type FileDownloadEventsRequestApiModel =
    (typeof FileDownloadEventsRequestApiModel)[keyof typeof FileDownloadEventsRequestApiModel]

export const FileDownloadEventsRequestApiModel = {
    Events: 'events',
} as const

/**
 * Typed configuration for the events model.
 */
export interface FileDownloadEventsRequestApi {
    file: FileDownloadDestinationFileConfigApi
    model: FileDownloadEventsRequestApiModel
    include?: string[]
    exclude?: string[]
    data_interval_start: string
    data_interval_end: string
}

export type FileDownloadPersonsRequestApiModel =
    (typeof FileDownloadPersonsRequestApiModel)[keyof typeof FileDownloadPersonsRequestApiModel]

export const FileDownloadPersonsRequestApiModel = {
    Persons: 'persons',
} as const

/**
 * Typed configuration for the persons model.
 */
export interface FileDownloadPersonsRequestApi {
    file: FileDownloadDestinationFileConfigApi
    model: FileDownloadPersonsRequestApiModel
    data_interval_start: string
    data_interval_end: string
}

export type FileDownloadSessionsRequestApiModel =
    (typeof FileDownloadSessionsRequestApiModel)[keyof typeof FileDownloadSessionsRequestApiModel]

export const FileDownloadSessionsRequestApiModel = {
    Sessions: 'sessions',
} as const

/**
 * Typed configuration for the sessions model.
 */
export interface FileDownloadSessionsRequestApi {
    file: FileDownloadDestinationFileConfigApi
    model: FileDownloadSessionsRequestApiModel
    data_interval_start: string
    data_interval_end: string
}

export type FileDownloadHogQLRequestApiModel =
    (typeof FileDownloadHogQLRequestApiModel)[keyof typeof FileDownloadHogQLRequestApiModel]

export const FileDownloadHogQLRequestApiModel = {
    Hogql: 'hogql',
} as const

/**
 * Typed configuration for the hogql model.
 */
export interface FileDownloadHogQLRequestApi {
    file: FileDownloadDestinationFileConfigApi
    model: FileDownloadHogQLRequestApiModel
    /** HogQL SELECT query whose results are exported. This model is in closed beta and is enabled per team; when it is not enabled, the request fails with a permission error that names HogQL batch exports. Contact PostHog support to request access. The query may reference the {data_interval_start} and {data_interval_end} placeholders. Provide a value for each placeholder the query references; missing referenced bounds are rejected, not inferred. When both bounds are supplied, they must span at most seven days. Neither supplied bound may be in the future. Without placeholders, the query runs unchanged, even if bounds are supplied. Every column in the SELECT clause must be a field or have an alias. It is recommended to limit the query with a WHERE clause, for example bounding timestamp on the events table, both to avoid exporting more rows than expected and because user queries run under stricter resource limits than the other models. */
    hogql_query: string
    /** HogQL modifiers to use when the query runs, as an object keyed by modifier name, for example {"convertToProjectTimezone": true}. Only supported when 'model' is 'hogql'. Each modifier set here overrides the project modifier with the same name, and the project modifiers apply to all others. If neither sets convertToProjectTimezone, it defaults to false, so timestamps are exported in UTC. Set it to true to export timestamps in the project timezone instead. Unknown modifier names are rejected. On update, the object replaces the modifiers stored on the export, so include every modifier to keep, or send null to remove them all. */
    hogql_modifiers?: HogQLQueryModifiersApi
    /** Start of the export interval. Required for the events, persons, and sessions models. For HogQL, required only when the query references {data_interval_start}. A supplied start must not be in the future. When both bounds are supplied, the interval must span at most seven days. */
    data_interval_start?: string
    /** End of the export interval. Required for the events, persons, and sessions models. For HogQL, required only when the query references {data_interval_end}. A supplied end must not be in the future or precede a supplied start. Bounds replace HogQL placeholders; they do not add filters to the query. */
    data_interval_end?: string
}

export type CreateFileDownloadRequestApi =
    | FileDownloadEventsRequestApi
    | FileDownloadPersonsRequestApi
    | FileDownloadSessionsRequestApi
    | FileDownloadHogQLRequestApi

/**
 * Typed output for view set `create`.
 */
export interface CreateOutputApi {
    id: string
}

export type RetrieveBasicOutputApiStatus =
    (typeof RetrieveBasicOutputApiStatus)[keyof typeof RetrieveBasicOutputApiStatus]

export const RetrieveBasicOutputApiStatus = {
    Starting: 'Starting',
    Running: 'Running',
    Cancelled: 'Cancelled',
} as const

/**
 * Typed output for view set `retrieve` with any of the statuses without extra output.
 */
export interface RetrieveBasicOutputApi {
    status: RetrieveBasicOutputApiStatus
}

export type RetrieveCompletedOutputApiStatus =
    (typeof RetrieveCompletedOutputApiStatus)[keyof typeof RetrieveCompletedOutputApiStatus]

export const RetrieveCompletedOutputApiStatus = {
    Completed: 'Completed',
} as const

/**
 * Typed output for view set `retrieve` with completed status.
 */
export interface RetrieveCompletedOutputApi {
    status: RetrieveCompletedOutputApiStatus
    files: string[]
    /**
     * Number of rows this run exported.
     * @nullable
     */
    records_completed: number | null
}

export type RetrieveFailedOutputApiStatus =
    (typeof RetrieveFailedOutputApiStatus)[keyof typeof RetrieveFailedOutputApiStatus]

export const RetrieveFailedOutputApiStatus = {
    Failed: 'Failed',
    FailedRetryable: 'FailedRetryable',
    FailedBilling: 'FailedBilling',
    TimedOut: 'TimedOut',
    Terminated: 'Terminated',
} as const

/**
 * Typed output for view set `retrieve` with any of the failed statuses.
 */
export interface RetrieveFailedOutputApi {
    status: RetrieveFailedOutputApiStatus
    error: string
}

export type RetrieveFileDownloadResponseApi =
    | RetrieveBasicOutputApi
    | RetrieveCompletedOutputApi
    | RetrieveFailedOutputApi

/**
 * * `hogql` - hogql
 */
export type FileDownloadHogQLModelEnumApi =
    (typeof FileDownloadHogQLModelEnumApi)[keyof typeof FileDownloadHogQLModelEnumApi]

export const FileDownloadHogQLModelEnumApi = {
    Hogql: 'hogql',
} as const

/**
 * Request shape for counting the rows a file download batch export would produce.
 */
export interface FileDownloadCountRowsRequestApi {
    /** Model to count rows for. Only 'hogql' is supported.
     *
     * * `hogql` - hogql */
    model: FileDownloadHogQLModelEnumApi
    /** HogQL SELECT query whose results are exported. This model is in closed beta and is enabled per team; when it is not enabled, the request fails with a permission error that names HogQL batch exports. Contact PostHog support to request access. The query may reference the {data_interval_start} and {data_interval_end} placeholders. Provide a value for each placeholder the query references; missing referenced bounds are rejected, not inferred. When both bounds are supplied, they must span at most seven days. Neither supplied bound may be in the future. Without placeholders, the query runs unchanged, even if bounds are supplied. Every column in the SELECT clause must be a field or have an alias. It is recommended to limit the query with a WHERE clause, for example bounding timestamp on the events table, both to avoid exporting more rows than expected and because user queries run under stricter resource limits than the other models. */
    hogql_query: string
    /** HogQL modifiers to use when the query runs, as an object keyed by modifier name, for example {"convertToProjectTimezone": true}. Only supported when 'model' is 'hogql'. Each modifier set here overrides the project modifier with the same name, and the project modifiers apply to all others. If neither sets convertToProjectTimezone, it defaults to false, so timestamps are exported in UTC. Set it to true to export timestamps in the project timezone instead. Unknown modifier names are rejected. On update, the object replaces the modifiers stored on the export, so include every modifier to keep, or send null to remove them all. */
    hogql_modifiers?: HogQLQueryModifiersApi
    /** Start of the export interval. Required for the events, persons, and sessions models. For HogQL, required only when the query references {data_interval_start}. A supplied start must not be in the future. When both bounds are supplied, the interval must span at most seven days. */
    data_interval_start?: string
    /** End of the export interval. Required for the events, persons, and sessions models. For HogQL, required only when the query references {data_interval_end}. A supplied end must not be in the future or precede a supplied start. Bounds replace HogQL placeholders; they do not add filters to the query. */
    data_interval_end?: string
}

/**
 * Typed output for view set `count_rows`.
 */
export interface FileDownloadCountRowsResponseApi {
    /**
     * Number of rows the query returns with the supplied interval bounds. Data arriving between counting and exporting can change the result.
     * @minimum 0
     */
    count: number
}

/**
 * * `events` - events
 */
export type FileDownloadEventsRequestModelEnumApi =
    (typeof FileDownloadEventsRequestModelEnumApi)[keyof typeof FileDownloadEventsRequestModelEnumApi]

export const FileDownloadEventsRequestModelEnumApi = {
    Events: 'events',
} as const

/**
 * * `persons` - persons
 */
export type FileDownloadPersonsRequestModelEnumApi =
    (typeof FileDownloadPersonsRequestModelEnumApi)[keyof typeof FileDownloadPersonsRequestModelEnumApi]

export const FileDownloadPersonsRequestModelEnumApi = {
    Persons: 'persons',
} as const

/**
 * * `sessions` - sessions
 */
export type FileDownloadSessionsRequestModelEnumApi =
    (typeof FileDownloadSessionsRequestModelEnumApi)[keyof typeof FileDownloadSessionsRequestModelEnumApi]

export const FileDownloadSessionsRequestModelEnumApi = {
    Sessions: 'sessions',
} as const

/**
 * * `Starting` - Starting
 * * `Running` - Running
 * * `Cancelled` - Cancelled
 */
export type RetrieveBasicOutputStatusEnumApi =
    (typeof RetrieveBasicOutputStatusEnumApi)[keyof typeof RetrieveBasicOutputStatusEnumApi]

export const RetrieveBasicOutputStatusEnumApi = {
    Starting: 'Starting',
    Running: 'Running',
    Cancelled: 'Cancelled',
} as const

/**
 * * `Completed` - Completed
 */
export type RetrieveCompletedOutputStatusEnumApi =
    (typeof RetrieveCompletedOutputStatusEnumApi)[keyof typeof RetrieveCompletedOutputStatusEnumApi]

export const RetrieveCompletedOutputStatusEnumApi = {
    Completed: 'Completed',
} as const

/**
 * * `Failed` - Failed
 * * `FailedRetryable` - FailedRetryable
 * * `FailedBilling` - FailedBilling
 * * `Terminated` - Terminated
 * * `TimedOut` - TimedOut
 */
export type RetrieveFailedOutputStatusEnumApi =
    (typeof RetrieveFailedOutputStatusEnumApi)[keyof typeof RetrieveFailedOutputStatusEnumApi]

export const RetrieveFailedOutputStatusEnumApi = {
    Failed: 'Failed',
    FailedRetryable: 'FailedRetryable',
    FailedBilling: 'FailedBilling',
    Terminated: 'Terminated',
    TimedOut: 'TimedOut',
} as const

/**
 * * `Databricks` - Databricks
 */
export type DatabricksDestinationRequestTypeEnumApi =
    (typeof DatabricksDestinationRequestTypeEnumApi)[keyof typeof DatabricksDestinationRequestTypeEnumApi]

export const DatabricksDestinationRequestTypeEnumApi = {
    Databricks: 'Databricks',
} as const

/**
 * * `AzureBlob` - AzureBlob
 */
export type AzureBlobDestinationRequestTypeEnumApi =
    (typeof AzureBlobDestinationRequestTypeEnumApi)[keyof typeof AzureBlobDestinationRequestTypeEnumApi]

export const AzureBlobDestinationRequestTypeEnumApi = {
    AzureBlob: 'AzureBlob',
} as const

/**
 * * `BigQuery` - BigQuery
 */
export type BigQueryDestinationRequestTypeEnumApi =
    (typeof BigQueryDestinationRequestTypeEnumApi)[keyof typeof BigQueryDestinationRequestTypeEnumApi]

export const BigQueryDestinationRequestTypeEnumApi = {
    BigQuery: 'BigQuery',
} as const

/**
 * * `Postgres` - Postgres
 */
export type PostgresDestinationRequestTypeEnumApi =
    (typeof PostgresDestinationRequestTypeEnumApi)[keyof typeof PostgresDestinationRequestTypeEnumApi]

export const PostgresDestinationRequestTypeEnumApi = {
    Postgres: 'Postgres',
} as const

/**
 * * `AwsS3` - AwsS3
 */
export type AwsS3DestinationRequestTypeEnumApi =
    (typeof AwsS3DestinationRequestTypeEnumApi)[keyof typeof AwsS3DestinationRequestTypeEnumApi]

export const AwsS3DestinationRequestTypeEnumApi = {
    AwsS3: 'AwsS3',
} as const

/**
 * * `S3Compatible` - S3Compatible
 */
export type S3CompatibleDestinationRequestTypeEnumApi =
    (typeof S3CompatibleDestinationRequestTypeEnumApi)[keyof typeof S3CompatibleDestinationRequestTypeEnumApi]

export const S3CompatibleDestinationRequestTypeEnumApi = {
    S3Compatible: 'S3Compatible',
} as const

/**
 * * `Snowflake` - Snowflake
 */
export type SnowflakeDestinationRequestTypeEnumApi =
    (typeof SnowflakeDestinationRequestTypeEnumApi)[keyof typeof SnowflakeDestinationRequestTypeEnumApi]

export const SnowflakeDestinationRequestTypeEnumApi = {
    Snowflake: 'Snowflake',
} as const

/**
 * * `Redshift` - Redshift
 */
export type RedshiftDestinationRequestTypeEnumApi =
    (typeof RedshiftDestinationRequestTypeEnumApi)[keyof typeof RedshiftDestinationRequestTypeEnumApi]

export const RedshiftDestinationRequestTypeEnumApi = {
    Redshift: 'Redshift',
} as const

export type BatchExportsListParams = {
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type BatchExportsBackfillsListParams = {
    /**
     * The pagination cursor value.
     */
    cursor?: string
    /**
     * Which field to use when ordering the results.
     */
    ordering?: string
}

export type BatchExportsRunsListParams = {
    /**
     * Only return runs created at or after this point. Accepts an ISO-8601 datetime or a relative value like `-7d`. Defaults to `-7d`. Ignored when ordering by `data_interval_start`.
     */
    after?: string
    /**
     * Only return runs created at or before this point. Accepts an ISO-8601 datetime or a relative value like `-1d`. Defaults to now. Ignored when ordering by `data_interval_start`.
     */
    before?: string
    /**
     * The pagination cursor value.
     */
    cursor?: string
    /**
     * Only return runs whose data interval ends at or before this point. Accepts an ISO-8601 datetime or a relative value like `-1d`. Defaults to now. Only applies when ordering by `data_interval_start`.
     */
    end?: string
    /**
     * Which field to use when ordering the results.
     */
    ordering?: string
    /**
     * Only return runs whose data interval starts at or after this point. Accepts an ISO-8601 datetime or a relative value like `-7d`. Defaults to `-7d`. Only applies when ordering by `data_interval_start`.
     */
    start?: string
    /**
     * Only return runs in these statuses. Repeat the parameter to pass more than one status.
     */
    status?: BatchExportsRunsListStatusItem[]
}

/**
 * * `Cancelled` - Cancelled
 * * `Completed` - Completed
 * * `ContinuedAsNew` - Continued As New
 * * `Failed` - Failed
 * * `FailedRetryable` - Failed Retryable
 * * `FailedBilling` - Failed Billing
 * * `Terminated` - Terminated
 * * `TimedOut` - Timedout
 * * `Running` - Running
 * * `Starting` - Starting
 */
export type BatchExportsRunsListStatusItem =
    (typeof BatchExportsRunsListStatusItem)[keyof typeof BatchExportsRunsListStatusItem]

export const BatchExportsRunsListStatusItem = {
    Cancelled: 'Cancelled',
    Completed: 'Completed',
    ContinuedAsNew: 'ContinuedAsNew',
    Failed: 'Failed',
    FailedRetryable: 'FailedRetryable',
    FailedBilling: 'FailedBilling',
    Terminated: 'Terminated',
    TimedOut: 'TimedOut',
    Running: 'Running',
    Starting: 'Starting',
} as const

export type BatchExportsRunsLogsRetrieveParams = {
    /**
     * Only return entries after this ISO 8601 timestamp. Defaults to 7 days ago; pass an explicit value to read further back.
     */
    after?: string
    /**
     * Only return entries before this ISO 8601 timestamp.
     */
    before?: string
    /**
     * Filter logs to a specific execution instance.
     * @minLength 1
     */
    instance_id?: string
    /**
     * Comma-separated log levels to include, e.g. 'WARN,ERROR'. Valid levels: DEBUG, LOG, INFO, WARN, ERROR.
     * @minLength 1
     */
    level?: string
    /**
     * Maximum number of log entries to return (1-500, default 50).
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * Number of log entries to skip before the first returned entry (default 0).
     * @minimum 0
     */
    offset?: number
    /**
     * Case-insensitive substring search across log messages.
     * @minLength 1
     */
    search?: string
}

export type BatchExportsLogsRetrieveParams = {
    /**
     * Only return entries after this ISO 8601 timestamp. Defaults to 7 days ago; pass an explicit value to read further back.
     */
    after?: string
    /**
     * Only return entries before this ISO 8601 timestamp.
     */
    before?: string
    /**
     * Filter logs to a specific execution instance.
     * @minLength 1
     */
    instance_id?: string
    /**
     * Comma-separated log levels to include, e.g. 'WARN,ERROR'. Valid levels: DEBUG, LOG, INFO, WARN, ERROR.
     * @minLength 1
     */
    level?: string
    /**
     * Maximum number of log entries to return (1-500, default 50).
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * Number of log entries to skip before the first returned entry (default 0).
     * @minimum 0
     */
    offset?: number
    /**
     * Case-insensitive substring search across log messages.
     * @minLength 1
     */
    search?: string
}

export type FileDownloadBatchExportsListParams = {
    /**
     * Number of results to return per page.
     * @maximum 1000
     */
    limit?: number
    /**
     * The initial index from which to return the results.
     */
    offset?: number
}

export type FileDownloadBatchExportsLogsRetrieveParams = {
    /**
     * Only return entries after this ISO 8601 timestamp. Defaults to 7 days ago; pass an explicit value to read further back.
     */
    after?: string
    /**
     * Only return entries before this ISO 8601 timestamp.
     */
    before?: string
    /**
     * Filter logs to a specific execution instance.
     * @minLength 1
     */
    instance_id?: string
    /**
     * Comma-separated log levels to include, e.g. 'WARN,ERROR'. Valid levels: DEBUG, LOG, INFO, WARN, ERROR.
     * @minLength 1
     */
    level?: string
    /**
     * Maximum number of log entries to return (1-500, default 50).
     * @minimum 1
     * @maximum 500
     */
    limit?: number
    /**
     * Number of log entries to skip before the first returned entry (default 0).
     * @minimum 0
     */
    offset?: number
    /**
     * Case-insensitive substring search across log messages.
     * @minLength 1
     */
    search?: string
}
