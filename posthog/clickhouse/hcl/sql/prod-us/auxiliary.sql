-- AUTO-GENERATED from the declarative HCL by ops/gen-sql.sh — do not edit.
-- Full CREATE schema for the prod-us/aux node. Apply to a fresh ClickHouse to build it.

CREATE TABLE posthog.channel_definition (
  domain String,
  kind String,
  domain_type Nullable(String),
  type_if_paid Nullable(String),
  type_if_organic Nullable(String)
) ENGINE = Distributed('posthog_single_shard', 'posthog', 'channel_definition', rand());
CREATE TABLE posthog.cohortpeople (
  person_id UUID,
  cohort_id Int64,
  team_id Int64,
  sign Int8,
  version UInt64
) ENGINE = Distributed('posthog_single_shard', 'posthog', 'cohortpeople', rand());
CREATE TABLE posthog.email_status_data (
  team_id Int64,
  message_id UUID,
  status LowCardinality(String),
  version UInt64,
  created_at DateTime64(6, 'UTC'),
  status_at DateTime64(6, 'UTC'),
  reason String,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.email_status_data', '{replica}-{shard}', version) ORDER BY (team_id, message_id) PARTITION BY toYYYYMMDD(created_at) TTL toDate(created_at) + toIntervalDay(31) SETTINGS index_granularity = 1024, ttl_only_drop_parts = 1;
CREATE TABLE posthog.email_status_events_data (
  team_id Int64,
  message_id UUID,
  status LowCardinality(String),
  version UInt64,
  created_at DateTime64(6, 'UTC'),
  status_at DateTime64(6, 'UTC'),
  reason String,
  recipient String,
  function_id String,
  sending_domain LowCardinality(String),
  scheduled_at Nullable(DateTime64(6, 'UTC')),
  provider_message_id String,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64,
  INDEX provider_message_id_idx provider_message_id TYPE bloom_filter(0.01) GRANULARITY 4
) ENGINE = ReplicatedMergeTree('/clickhouse/tables/noshard/posthog.email_status_events_data', '{replica}-{shard}') ORDER BY (team_id, created_at, message_id, status_at) PARTITION BY toYYYYMMDD(created_at) TTL toDate(created_at) + toIntervalDay(31) SETTINGS index_granularity = 1024, ttl_only_drop_parts = 1;
CREATE TABLE posthog.events (
  uuid UUID,
  event String,
  properties String CODEC(ZSTD(3)),
  timestamp DateTime64(6, 'UTC'),
  team_id Int64,
  source_id String,
  copy_id String,
  distinct_id String,
  elements_chain String,
  created_at DateTime64(6, 'UTC'),
  person_id UUID,
  person_created_at DateTime64(3),
  person_properties String CODEC(ZSTD(3)),
  group0_properties String CODEC(ZSTD(3)),
  group1_properties String CODEC(ZSTD(3)),
  group2_properties String CODEC(ZSTD(3)),
  group3_properties String CODEC(ZSTD(3)),
  group4_properties String CODEC(ZSTD(3)),
  group0_created_at DateTime64(3),
  group1_created_at DateTime64(3),
  group2_created_at DateTime64(3),
  group3_created_at DateTime64(3),
  group4_created_at DateTime64(3),
  person_mode Enum8('full'=0, 'propertyless'=1, 'force_upgrade'=2),
  historical_migration Bool,
  dmat_string_0 Nullable(String),
  dmat_string_1 Nullable(String),
  dmat_string_2 Nullable(String),
  dmat_string_3 Nullable(String),
  dmat_string_4 Nullable(String),
  dmat_string_5 Nullable(String),
  dmat_string_6 Nullable(String),
  dmat_string_7 Nullable(String),
  dmat_string_8 Nullable(String),
  dmat_string_9 Nullable(String),
  $group_0 String COMMENT 'column_materializer::$group_0',
  $group_1 String COMMENT 'column_materializer::$group_1',
  $group_2 String COMMENT 'column_materializer::$group_2',
  $group_3 String COMMENT 'column_materializer::$group_3',
  $group_4 String COMMENT 'column_materializer::$group_4',
  $window_id String COMMENT 'column_materializer::$window_id',
  $session_id String COMMENT 'column_materializer::$session_id',
  $session_id_uuid Nullable(UInt128),
  elements_chain_href String COMMENT 'column_materializer::elements_chain::href',
  elements_chain_texts Array(String) COMMENT 'column_materializer::elements_chain::texts',
  elements_chain_ids Array(String) COMMENT 'column_materializer::elements_chain::ids',
  elements_chain_elements Array(Enum8('a'=1, 'button'=2, 'form'=3, 'input'=4, 'select'=5, 'textarea'=6, 'label'=7)) COMMENT 'column_materializer::elements_chain::elements',
  properties_group_custom Map(String, String),
  properties_group_ai Map(String, String),
  properties_group_feature_flags Map(String, String),
  person_properties_map_custom Map(String, String),
  _timestamp DateTime,
  _offset UInt64,
  inserted_at Nullable(DateTime64(6, 'UTC')) DEFAULT now64(),
  consumer_breadcrumbs Array(String)
) ENGINE = Distributed('posthog', 'posthog', 'sharded_events', sipHash64(distinct_id));
CREATE TABLE posthog.groups (
  group_type_index UInt8,
  group_key String,
  created_at DateTime64(3),
  team_id Int64,
  group_properties String,
  _timestamp DateTime,
  _offset UInt64,
  is_deleted Bool
) ENGINE = Distributed('posthog_single_shard', 'posthog', 'groups', rand());
CREATE TABLE posthog.heatmaps (
  session_id String,
  team_id Int64,
  distinct_id String,
  timestamp DateTime64(6, 'UTC'),
  x Int16,
  y Int16,
  scale_factor Int16,
  viewport_width Int16,
  viewport_height Int16,
  pointer_target_fixed Bool,
  current_url String,
  type LowCardinality(String),
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('posthog', 'posthog', 'sharded_heatmaps', cityHash64(concat(toString(team_id), '-', session_id, '-', toString(toDate(timestamp)))));
CREATE TABLE posthog.hog_invocation_results_data (
  team_id Int64,
  function_kind LowCardinality(String),
  function_id String,
  invocation_id String,
  parent_run_id String,
  status LowCardinality(String),
  attempts UInt8,
  is_retry UInt8,
  scheduled_at DateTime64(6, 'UTC'),
  first_scheduled_at DateTime64(6, 'UTC') DEFAULT scheduled_at,
  started_at Nullable(DateTime64(6, 'UTC')),
  finished_at Nullable(DateTime64(6, 'UTC')),
  duration_ms Nullable(UInt32),
  error_kind LowCardinality(String),
  error_message String,
  event_uuid String,
  distinct_id String,
  person_id String,
  invocation_globals String,
  version UInt64,
  is_deleted UInt8 DEFAULT 0,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64,
  INDEX status_idx status TYPE set(8) GRANULARITY 1,
  INDEX function_idx function_id TYPE bloom_filter(0.01) GRANULARITY 1,
  INDEX event_uuid_idx event_uuid TYPE bloom_filter(0.01) GRANULARITY 1,
  INDEX is_retry_idx is_retry TYPE set(2) GRANULARITY 1
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.hog_invocation_results_data', '{replica}-{shard}', version) ORDER BY (team_id, function_kind, function_id, invocation_id) PARTITION BY toYYYYMMDD(scheduled_at) TTL toDate(scheduled_at) + toIntervalDay(30) SETTINGS index_granularity = 1024, storage_policy = 's3_tiered', ttl_only_drop_parts = 1;
CREATE TABLE posthog.ingestion_warnings_v2 (
  team_id Int64,
  source LowCardinality(String),
  type LowCardinality(String),
  details String,
  timestamp DateTime64(6, 'UTC'),
  category LowCardinality(String) DEFAULT coalesce(nullIf(JSONExtractString(details, 'category'), ''), 'unknown'),
  severity LowCardinality(String) DEFAULT coalesce(nullIf(JSONExtractString(details, 'severity'), ''), 'warning'),
  pipeline_step LowCardinality(String) DEFAULT coalesce(nullIf(JSONExtractString(details, 'pipelineStep'), ''), 'unknown'),
  event_uuid Nullable(UUID) DEFAULT toUUIDOrNull(JSONExtractString(details, 'eventUuid')),
  distinct_id Nullable(String) DEFAULT nullIf(JSONExtractString(details, 'distinctId'), ''),
  group_key Nullable(String) DEFAULT nullIf(JSONExtractString(details, 'groupKey'), ''),
  person_id Nullable(UUID) DEFAULT toUUIDOrNull(JSONExtractString(details, 'personId')),
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = ReplicatedMergeTree('/clickhouse/tables/noshard/posthog.ingestion_warnings_v2', '{replica}-{shard}') ORDER BY (team_id, type, timestamp) PARTITION BY toYYYYMM(timestamp) TTL toDateTime(timestamp) + toIntervalDay(90) SETTINGS index_granularity = 8192;
CREATE TABLE posthog.ingestion_warnings_v2_distributed (
  team_id Int64,
  source LowCardinality(String),
  type LowCardinality(String),
  details String,
  timestamp DateTime64(6, 'UTC'),
  category LowCardinality(String) DEFAULT coalesce(nullIf(JSONExtractString(details, 'category'), ''), 'unknown'),
  severity LowCardinality(String) DEFAULT coalesce(nullIf(JSONExtractString(details, 'severity'), ''), 'warning'),
  pipeline_step LowCardinality(String) DEFAULT coalesce(nullIf(JSONExtractString(details, 'pipelineStep'), ''), 'unknown'),
  event_uuid Nullable(UUID) DEFAULT toUUIDOrNull(JSONExtractString(details, 'eventUuid')),
  distinct_id Nullable(String) DEFAULT nullIf(JSONExtractString(details, 'distinctId'), ''),
  group_key Nullable(String) DEFAULT nullIf(JSONExtractString(details, 'groupKey'), ''),
  person_id Nullable(UUID) DEFAULT toUUIDOrNull(JSONExtractString(details, 'personId')),
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('aux', 'posthog', 'ingestion_warnings_v2');
CREATE TABLE posthog.kafka_email_status (
  team_id Int64,
  message_id UUID,
  status LowCardinality(String),
  version UInt64,
  created_at DateTime64(6, 'UTC'),
  status_at DateTime64(6, 'UTC'),
  reason String
) ENGINE = Kafka(warpstream_cyclotron) SETTINGS kafka_format = 'JSONEachRow', kafka_group_name = 'clickhouse_email_status', kafka_max_block_size = 100000, kafka_num_consumers = 1, kafka_poll_timeout_ms = 10000, kafka_skip_broken_messages = 100, kafka_thread_per_consumer = 1, kafka_topic_list = 'clickhouse_email_status';
CREATE TABLE posthog.kafka_email_status_events (
  team_id Int64,
  message_id UUID,
  status LowCardinality(String),
  version UInt64,
  created_at DateTime64(6, 'UTC'),
  status_at DateTime64(6, 'UTC'),
  reason String,
  recipient String,
  function_id String,
  sending_domain LowCardinality(String),
  scheduled_at Nullable(DateTime64(6, 'UTC')),
  provider_message_id String
) ENGINE = Kafka(warpstream_cyclotron) SETTINGS kafka_format = 'JSONEachRow', kafka_group_name = 'clickhouse_email_status_events', kafka_max_block_size = 100000, kafka_num_consumers = 1, kafka_poll_timeout_ms = 10000, kafka_skip_broken_messages = 100, kafka_thread_per_consumer = 1, kafka_topic_list = 'clickhouse_email_status';
CREATE TABLE posthog.kafka_hog_invocation_results (
  team_id Int64,
  function_kind LowCardinality(String),
  function_id String,
  invocation_id String,
  parent_run_id String,
  status LowCardinality(String),
  attempts UInt8,
  is_retry UInt8,
  scheduled_at DateTime64(6, 'UTC'),
  first_scheduled_at DateTime64(6, 'UTC'),
  started_at Nullable(DateTime64(6, 'UTC')),
  finished_at Nullable(DateTime64(6, 'UTC')),
  duration_ms Nullable(UInt32),
  error_kind LowCardinality(String),
  error_message String,
  event_uuid String,
  distinct_id String,
  person_id String,
  invocation_globals String,
  version UInt64,
  is_deleted UInt8
) ENGINE = Kafka(warpstream_cyclotron) SETTINGS kafka_format = 'JSONEachRow', kafka_group_name = 'clickhouse_hog_invocation_results', kafka_max_block_size = 100000, kafka_num_consumers = 1, kafka_poll_timeout_ms = 10000, kafka_skip_broken_messages = 100, kafka_thread_per_consumer = 1, kafka_topic_list = 'clickhouse_hog_invocation_results';
CREATE TABLE posthog.kafka_ingestion_warnings_v2 (
  team_id Int64,
  source LowCardinality(String),
  type String,
  details String,
  timestamp DateTime64(6, 'UTC')
) ENGINE = Kafka(warpstream_ingestion) SETTINGS kafka_format = 'JSONEachRow', kafka_group_name = 'clickhouse_ingestion_warnings_v2', kafka_topic_list = 'clickhouse_ingestion_warnings';
CREATE TABLE posthog.kafka_message_assets (
  team_id Int64,
  function_kind LowCardinality(String),
  function_id String,
  parent_run_id String,
  invocation_id String,
  action_id String,
  kind LowCardinality(String),
  distinct_id String,
  person_id String,
  recipient String,
  subject String,
  status LowCardinality(String),
  sent_at DateTime64(6, 'UTC'),
  version UInt64,
  is_deleted UInt8,
  html String
) ENGINE = Kafka(warpstream_cyclotron) SETTINGS kafka_format = 'JSONEachRow', kafka_group_name = 'clickhouse_message_assets', kafka_skip_broken_messages = 100, kafka_topic_list = 'clickhouse_message_assets';
CREATE TABLE posthog.kafka_property_values (
  team_id Int64,
  property_type LowCardinality(String),
  property_key String,
  property_value String,
  property_count UInt64
) ENGINE = Kafka(warpstream_ingestion) SETTINGS kafka_format = 'JSONEachRow', kafka_group_name = 'clickhouse_property_values', kafka_num_consumers = 8, kafka_thread_per_consumer = 1, kafka_topic_list = 'clickhouse_property_values';
CREATE TABLE posthog.log_entries_data (
  team_id UInt64,
  log_source LowCardinality(String),
  log_source_id String,
  instance_id String,
  timestamp DateTime64(6, 'UTC'),
  level LowCardinality(String),
  message String,
  _timestamp DateTime,
  _offset UInt64
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.log_entries_data', '{replica}', _timestamp) ORDER BY (team_id, log_source, log_source_id, instance_id, timestamp) PARTITION BY toYYYYMMDD(timestamp) TTL toDate(timestamp) + toIntervalDay(7) TO VOLUME 'cold', toDate(timestamp) + toIntervalDay(90) SETTINGS index_granularity = 1024, storage_policy = 's3_tiered', ttl_only_drop_parts = 1;
CREATE TABLE posthog.log_entries_distributed (
  team_id UInt64,
  log_source LowCardinality(String),
  log_source_id String,
  instance_id String,
  timestamp DateTime64(6, 'UTC'),
  level LowCardinality(String),
  message String,
  _timestamp DateTime,
  _offset UInt64
) ENGINE = Distributed('aux', 'posthog', 'log_entries_data');
CREATE TABLE posthog.message_assets_data (
  team_id Int64,
  function_kind LowCardinality(String),
  function_id String,
  parent_run_id String,
  invocation_id String,
  action_id String,
  kind LowCardinality(String),
  distinct_id String,
  person_id String,
  recipient String,
  subject String,
  status LowCardinality(String),
  sent_at DateTime64(6, 'UTC'),
  version UInt64,
  is_deleted UInt8 DEFAULT 0,
  html String CODEC(ZSTD(3)),
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64,
  INDEX parent_run_idx parent_run_id TYPE bloom_filter(0.01) GRANULARITY 1,
  INDEX distinct_id_idx distinct_id TYPE bloom_filter(0.01) GRANULARITY 1,
  INDEX person_id_idx person_id TYPE bloom_filter(0.01) GRANULARITY 1,
  INDEX recipient_idx recipient TYPE bloom_filter(0.01) GRANULARITY 1
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.message_assets_data', '{replica}-{shard}', version) ORDER BY (team_id, function_kind, function_id, invocation_id, action_id) PARTITION BY toYYYYMMDD(sent_at) TTL toDate(sent_at) + toIntervalDay(30) SETTINGS index_granularity = 1024, ttl_only_drop_parts = 1;
CREATE TABLE posthog.person (
  id UUID,
  created_at DateTime64(3),
  team_id Int64,
  properties String,
  is_identified Int8,
  is_deleted Int8,
  version UInt64,
  last_seen_at Nullable(DateTime64(3)),
  _timestamp DateTime,
  _offset UInt64
) ENGINE = Distributed('posthog_single_shard', 'posthog', 'person', rand());
CREATE TABLE posthog.person_distinct_id2 (
  team_id Int64,
  distinct_id String,
  person_id UUID,
  is_deleted Int8,
  version Int64,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('posthog_single_shard', 'posthog', 'person_distinct_id2', rand());
CREATE TABLE posthog.person_distinct_id_overrides (
  team_id Int64,
  distinct_id String,
  person_id UUID,
  is_deleted Int8,
  version Int64,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('posthog_single_shard', 'posthog', 'person_distinct_id_overrides', rand());
CREATE TABLE posthog.person_group_membership_config (
  team_id Int64,
  group_type_index UInt8,
  enabled UInt8,
  version UInt64
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.person_group_membership_config', '{replica}-{shard}', version) ORDER BY (team_id) SETTINGS index_granularity = 8192;
CREATE TABLE posthog.person_static_cohort (
  id UUID,
  person_id UUID,
  cohort_id Int64,
  team_id Int64,
  _timestamp DateTime,
  _offset UInt64
) ENGINE = Distributed('posthog_single_shard', 'posthog', 'person_static_cohort', rand());
CREATE TABLE posthog.property_values (
  team_id Int64 CODEC(DoubleDelta, ZSTD(1)),
  property_type LowCardinality(String),
  property_key LowCardinality(String),
  property_value String,
  property_count SimpleAggregateFunction(sum, UInt64),
  last_seen SimpleAggregateFunction(max, DateTime) DEFAULT now(),
  INDEX idx_property_value_ngrambf lower(property_value) TYPE ngrambf_v1(3, 32768, 3, 0) GRANULARITY 1
) ENGINE = ReplicatedAggregatingMergeTree('/clickhouse/tables/noshard/posthog.property_values', '{replica}-{shard}') ORDER BY (team_id, property_type, property_key, property_value) TTL last_seen + toIntervalDay(30) SETTINGS index_granularity = 8192;
CREATE TABLE posthog.property_values_distributed (
  team_id Int64 CODEC(DoubleDelta, ZSTD(1)),
  property_type LowCardinality(String),
  property_key LowCardinality(String),
  property_value String,
  property_count SimpleAggregateFunction(sum, UInt64),
  last_seen SimpleAggregateFunction(max, DateTime) DEFAULT now()
) ENGINE = Distributed('aux', 'posthog', 'property_values');
CREATE TABLE posthog.query_log_archive (
  initial_query_start_time DateTime64(6, 'UTC'),
  team_id Int64,
  initial_query_id String,
  is_initial_query SimpleAggregateFunction(max, UInt8),
  hostname SimpleAggregateFunction(max, LowCardinality(String)),
  user SimpleAggregateFunction(max, LowCardinality(String)),
  type SimpleAggregateFunction(max, Enum8('QueryStart'=1, 'QueryFinish'=2, 'ExceptionBeforeStart'=3, 'ExceptionWhileProcessing'=4)),
  event_time_microseconds SimpleAggregateFunction(max, DateTime64(6, 'UTC')),
  query_duration_ms SimpleAggregateFunction(max, UInt64),
  read_rows SimpleAggregateFunction(sum, UInt64),
  read_bytes SimpleAggregateFunction(sum, UInt64),
  written_rows SimpleAggregateFunction(sum, UInt64),
  written_bytes SimpleAggregateFunction(sum, UInt64),
  result_rows SimpleAggregateFunction(sum, UInt64),
  result_bytes SimpleAggregateFunction(sum, UInt64),
  memory_usage SimpleAggregateFunction(max, UInt64),
  memory_usage_sum SimpleAggregateFunction(sum, UInt64),
  peak_threads_usage SimpleAggregateFunction(sum, UInt64),
  execution_count SimpleAggregateFunction(sum, UInt64),
  current_database SimpleAggregateFunction(max, LowCardinality(String)),
  query SimpleAggregateFunction(max, String),
  normalized_query_hash SimpleAggregateFunction(max, UInt64),
  query_kind_by_root SimpleAggregateFunction(max, Tuple(UInt8, String)),
  tables SimpleAggregateFunction(max, Array(String)),
  exception_code SimpleAggregateFunction(max, Int32),
  exception SimpleAggregateFunction(max, String),
  stack_trace SimpleAggregateFunction(max, String),
  ProfileEvents_SelectedRows SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_SelectedBytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_RealTimeMicroseconds SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_OSCPUVirtualTimeMicroseconds SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_UserTimeMicroseconds SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_SystemTimeMicroseconds SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_SelectedParts SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_SelectedMarks SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_NetworkReceiveBytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_NetworkSendBytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_ReadBufferFromFileDescriptorReadBytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_WriteBufferFromFileDescriptorWriteBytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3Clients SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3DeleteObjects SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3CopyObject SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3ListObjects SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3HeadObject SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3GetObjectAttributes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3CreateMultipartUpload SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3UploadPartCopy SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3UploadPart SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3AbortMultipartUpload SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3CompleteMultipartUpload SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3PutObject SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3GetObject SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_ReadBufferFromS3Bytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_WriteBufferFromS3Bytes SimpleAggregateFunction(sum, UInt64),
  lc_org_id SimpleAggregateFunction(max, String),
  lc_user_id SimpleAggregateFunction(max, Int64),
  lc_session_id SimpleAggregateFunction(max, String),
  lc_is_impersonated SimpleAggregateFunction(max, Bool),
  lc_workflow SimpleAggregateFunction(max, LowCardinality(String)),
  lc_kind SimpleAggregateFunction(max, LowCardinality(String)),
  lc_id SimpleAggregateFunction(max, String),
  lc_route_id SimpleAggregateFunction(max, String),
  lc_access_method SimpleAggregateFunction(max, LowCardinality(String)),
  lc_api_key_label SimpleAggregateFunction(max, String),
  lc_api_key_mask SimpleAggregateFunction(max, String),
  lc_query_type SimpleAggregateFunction(max, LowCardinality(String)),
  lc_product SimpleAggregateFunction(max, LowCardinality(String)),
  lc_chargeable SimpleAggregateFunction(max, Bool),
  lc_name SimpleAggregateFunction(max, String),
  lc_request_name SimpleAggregateFunction(max, String),
  lc_client_query_id SimpleAggregateFunction(max, String),
  lc_dashboard_id SimpleAggregateFunction(max, Int64),
  lc_insight_id SimpleAggregateFunction(max, Int64),
  lc_cohort_id SimpleAggregateFunction(max, Int64),
  lc_batch_export_id SimpleAggregateFunction(max, String),
  lc_experiment_id SimpleAggregateFunction(max, Int64),
  lc_experiment_feature_flag_key SimpleAggregateFunction(max, String),
  lc_alert_config_id SimpleAggregateFunction(max, String),
  lc_feature SimpleAggregateFunction(max, LowCardinality(String)),
  lc_table_id SimpleAggregateFunction(max, String),
  lc_warehouse_query SimpleAggregateFunction(max, Bool),
  lc_person_on_events_mode SimpleAggregateFunction(max, LowCardinality(String)),
  lc_service_name SimpleAggregateFunction(max, LowCardinality(String)),
  lc_workload SimpleAggregateFunction(max, LowCardinality(String)),
  lc_query__kind SimpleAggregateFunction(max, LowCardinality(String)),
  lc_query__query SimpleAggregateFunction(max, String),
  lc_query SimpleAggregateFunction(max, String),
  lc_modifiers SimpleAggregateFunction(max, String),
  lc_temporal__workflow_namespace SimpleAggregateFunction(max, LowCardinality(String)),
  lc_temporal__workflow_type SimpleAggregateFunction(max, LowCardinality(String)),
  lc_temporal__workflow_id SimpleAggregateFunction(max, String),
  lc_temporal__workflow_run_id SimpleAggregateFunction(max, String),
  lc_temporal__activity_type SimpleAggregateFunction(max, LowCardinality(String)),
  lc_temporal__activity_id SimpleAggregateFunction(max, String),
  lc_temporal__attempt SimpleAggregateFunction(max, Int64),
  lc_dagster__job_name SimpleAggregateFunction(max, LowCardinality(String)),
  lc_dagster__run_id SimpleAggregateFunction(max, String),
  lc_dagster__owner SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_name SimpleAggregateFunction(max, String),
  lc_experiment_metric_name SimpleAggregateFunction(max, String),
  lc_experiment_execution_path SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_metric_type SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_funnel_order_type SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_exposures_path SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_metric_events_path SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_query_surface SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_precompute_table SimpleAggregateFunction(max, String),
  lc_experiment_query_group_id SimpleAggregateFunction(max, String),
  lc_experiment_precompute_skip_reason SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_scan_date_from SimpleAggregateFunction(max, String),
  lc_experiment_scan_date_to SimpleAggregateFunction(max, String),
  lc_precompute_window_start SimpleAggregateFunction(max, String),
  lc_precompute_window_end SimpleAggregateFunction(max, String),
  lc_plan_fingerprint SimpleAggregateFunction(max, String),
  lc_estimated_rows SimpleAggregateFunction(max, Int64),
  lc_estimated_bytes SimpleAggregateFunction(max, Int64),
  log_comment SimpleAggregateFunction(max, String),
  query_id String,
  event_time DateTime('UTC'),
  event_date Date,
  query_start_time DateTime('UTC'),
  query_start_time_microseconds DateTime64(6, 'UTC'),
  query_kind LowCardinality(String),
  formatted_query String,
  query_shape String,
  hogql_shape String,
  exception_name String,
  ProfileEvents Map(String, UInt64)
) ENGINE = Distributed('ops', 'posthog', 'sharded_query_log_archive_v3');
CREATE TABLE posthog.raw_error_tracking_fingerprint_issue_state (
  team_id Int64,
  fingerprint String,
  issue_id UUID,
  issue_name Nullable(String),
  issue_description Nullable(String),
  issue_status String,
  issue_severity Nullable(String),
  assigned_user_id Nullable(Int64),
  assigned_role_id Nullable(UUID),
  first_seen DateTime64(3, 'UTC'),
  is_deleted Int8,
  version Int64,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64,
  INDEX kafka_timestamp_minmax_raw_error_tracking_fingerprint_issue_state _timestamp TYPE minmax GRANULARITY 3
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.raw_error_tracking_fingerprint_issue_state', '{replica}-{shard}', version) ORDER BY (team_id, fingerprint) SETTINGS index_granularity = 512;
CREATE TABLE posthog.raw_error_tracking_issue_tags (
  team_id Int64,
  issue_id UUID,
  key String,
  value Nullable(Int8),
  is_deleted Int8,
  version Int64,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64,
  INDEX kafka_timestamp_minmax_raw_error_tracking_issue_tags _timestamp TYPE minmax GRANULARITY 3
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.raw_error_tracking_issue_tags', '{replica}-{shard}', version) ORDER BY (team_id, key, issue_id) SETTINGS index_granularity = 512;
CREATE TABLE posthog.raw_sessions (
  team_id Int64,
  session_id_v7 UInt128,
  distinct_id AggregateFunction(argMax, String, DateTime64(6, 'UTC')),
  min_timestamp SimpleAggregateFunction(min, DateTime64(6, 'UTC')),
  max_timestamp SimpleAggregateFunction(max, DateTime64(6, 'UTC')),
  max_inserted_at SimpleAggregateFunction(max, DateTime64(6, 'UTC')),
  urls SimpleAggregateFunction(groupUniqArrayArray, Array(String)),
  entry_url AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  end_url AggregateFunction(argMax, String, DateTime64(6, 'UTC')),
  last_external_click_url AggregateFunction(argMax, String, DateTime64(6, 'UTC')),
  initial_browser AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_browser_version AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_os AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_os_version AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_device_type AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_viewport_width AggregateFunction(argMin, Int64, DateTime64(6, 'UTC')),
  initial_viewport_height AggregateFunction(argMin, Int64, DateTime64(6, 'UTC')),
  initial_geoip_country_code AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_geoip_subdivision_1_code AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_geoip_subdivision_1_name AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_geoip_subdivision_city_name AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_geoip_time_zone AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_referring_domain AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_utm_source AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_utm_campaign AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_utm_medium AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_utm_term AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_utm_content AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_gclid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_gad_source AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_gclsrc AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_dclid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_gbraid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_wbraid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_fbclid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_msclkid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_twclid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_li_fat_id AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_mc_cid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_igshid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_ttclid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_epik AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_qclid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_sccid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial__kx AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  initial_irclid AggregateFunction(argMin, String, DateTime64(6, 'UTC')),
  pageview_count SimpleAggregateFunction(sum, Int64),
  pageview_uniq AggregateFunction(uniq, Nullable(UUID)),
  autocapture_count SimpleAggregateFunction(sum, Int64),
  autocapture_uniq AggregateFunction(uniq, Nullable(UUID)),
  screen_count SimpleAggregateFunction(sum, Int64),
  screen_uniq AggregateFunction(uniq, Nullable(UUID)),
  maybe_has_session_replay SimpleAggregateFunction(max, Bool),
  page_screen_autocapture_uniq_up_to AggregateFunction(uniqUpTo(1), Nullable(UUID)),
  vitals_lcp AggregateFunction(argMin, Nullable(Float64), DateTime64(6, 'UTC'))
) ENGINE = Distributed('sessions', 'posthog', 'raw_sessions', cityHash64(session_id_v7));
CREATE TABLE posthog.session_replay_events (
  session_id String,
  team_id Int64,
  distinct_id String,
  min_first_timestamp SimpleAggregateFunction(min, DateTime64(6, 'UTC')),
  max_last_timestamp SimpleAggregateFunction(max, DateTime64(6, 'UTC')),
  first_url AggregateFunction(argMin, Nullable(String), DateTime64(6, 'UTC')),
  click_count SimpleAggregateFunction(sum, Int64),
  keypress_count SimpleAggregateFunction(sum, Int64),
  mouse_activity_count SimpleAggregateFunction(sum, Int64),
  active_milliseconds SimpleAggregateFunction(sum, Int64),
  console_log_count SimpleAggregateFunction(sum, Int64),
  console_warn_count SimpleAggregateFunction(sum, Int64),
  console_error_count SimpleAggregateFunction(sum, Int64),
  size SimpleAggregateFunction(sum, Int64),
  message_count SimpleAggregateFunction(sum, Int64),
  event_count SimpleAggregateFunction(sum, Int64),
  _timestamp SimpleAggregateFunction(max, DateTime),
  snapshot_source AggregateFunction(argMin, Nullable(String), DateTime64(6, 'UTC')),
  all_urls SimpleAggregateFunction(groupUniqArrayArray, Array(String)),
  snapshot_library AggregateFunction(argMin, Nullable(String), DateTime64(6, 'UTC')),
  block_first_timestamps SimpleAggregateFunction(groupArrayArray, Array(DateTime64(6, 'UTC'))),
  block_last_timestamps SimpleAggregateFunction(groupArrayArray, Array(DateTime64(6, 'UTC'))),
  block_urls SimpleAggregateFunction(groupArrayArray, Array(String)),
  retention_period_days SimpleAggregateFunction(max, Nullable(Int64)),
  is_deleted SimpleAggregateFunction(max, UInt8) DEFAULT 0,
  ai_tags_fixed SimpleAggregateFunction(groupUniqArrayArray, Array(String)),
  ai_tags_freeform SimpleAggregateFunction(groupUniqArrayArray, Array(String)),
  ai_highlighted SimpleAggregateFunction(max, UInt8) DEFAULT 0,
  snapshot_mode_v2 AggregateFunction(argMin, Nullable(String), DateTime64(6, 'UTC'))
) ENGINE = Distributed('posthog', 'posthog', 'sharded_session_replay_events', sipHash64(distinct_id));
CREATE TABLE posthog.sharded_billing_usage_records (
  schema_version UInt8,
  record_id String,
  producer_id LowCardinality(String),
  team_id Int64,
  organization_id UUID,
  usage_key LowCardinality(String),
  unit LowCardinality(String),
  quantity Int64,
  timestamp DateTime64(6, 'UTC'),
  inserted_at DateTime64(6, 'UTC'),
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.sharded_billing_usage_records', '{replica}', inserted_at) ORDER BY (team_id, toDate(timestamp), producer_id, usage_key, record_id) PARTITION BY toYYYYMM(timestamp) SETTINGS index_granularity = 8192;
CREATE TABLE posthog.sharded_conversion_goal_attributed_preaggregated (
  team_id Int64,
  job_id UUID,
  person_id UUID,
  conversion_timestamp DateTime64(6, 'UTC'),
  conversion_value Float64,
  touchpoint_timestamp DateTime64(6, 'UTC'),
  touchpoint_weight Float64,
  campaign_name String,
  source_name String,
  medium_name String,
  content_name String,
  term_name String,
  referring_domain_name String,
  gclid_name String,
  fbclid_name String,
  gad_source_name String,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at Date DEFAULT today() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.conversion_goal_attributed_preaggregated', '{replica}-{shard}', computed_at) ORDER BY (team_id, job_id, person_id, conversion_timestamp, touchpoint_timestamp) PARTITION BY toYYYYMMDD(expires_at) TTL expires_at SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_experiment_metric_events_preaggregated (
  team_id Int64,
  job_id UUID,
  entity_id String,
  distinct_id String,
  person_id UUID DEFAULT toUUIDOrZero(entity_id),
  timestamp DateTime64(6, 'UTC'),
  event_uuid UUID,
  session_id String,
  numeric_value Float64 DEFAULT 0,
  steps Array(UInt8) DEFAULT [],
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at Date DEFAULT today() + toIntervalDay(7),
  uuid UUID ALIAS event_uuid,
  inserted_at Nullable(DateTime64(6, 'UTC')) ALIAS NULL
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.experiment_metric_events_preaggregated', '{replica}-{shard}', computed_at) ORDER BY (team_id, job_id, entity_id, timestamp, event_uuid) PARTITION BY toYYYYMMDD(expires_at) TTL expires_at SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_ingestion_warnings (
  team_id Int64,
  source LowCardinality(String),
  type String,
  details String,
  timestamp DateTime64(6, 'UTC'),
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = ReplicatedMergeTree('/clickhouse/tables/reshard/{shard}/posthog.sharded_ingestion_warnings', '{replica}') ORDER BY (team_id, toHour(timestamp), type, source, timestamp) PARTITION BY toYear(timestamp) SETTINGS index_granularity = 8192;
CREATE TABLE posthog.sharded_marketing_conversions_preaggregated (
  team_id Int64,
  job_id UUID,
  person_id UUID,
  conversion_timestamp DateTime64(6, 'UTC'),
  conversion_math_value Float64,
  session_id String,
  campaign_name String,
  source_name String,
  medium_name String,
  content_name String,
  term_name String,
  referring_domain_name String,
  gclid_name String,
  fbclid_name String,
  gad_source_name String,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at Date DEFAULT today() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.marketing_conversions_preaggregated', '{replica}-{shard}', computed_at) ORDER BY (team_id, job_id, person_id, conversion_timestamp) PARTITION BY toYYYYMMDD(expires_at) TTL expires_at SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_marketing_costs_preaggregated (
  team_id Int64,
  job_id UUID,
  source_id String,
  source_name String,
  grain LowCardinality(String),
  match_key String,
  campaign_id String,
  campaign_name String,
  ad_group_id String,
  ad_group_name String,
  ad_id String,
  ad_name String,
  cost_date Date,
  cost Float64,
  clicks Float64,
  impressions Float64,
  reported_conversions Float64,
  reported_conversion_value Float64,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at Date DEFAULT today() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.marketing_costs_preaggregated', '{replica}-{shard}', computed_at) ORDER BY (team_id, job_id, source_name, grain, campaign_id, ad_group_id, ad_id, cost_date) PARTITION BY toYYYYMMDD(expires_at) TTL expires_at SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_marketing_touchpoints_preaggregated (
  team_id Int64,
  job_id UUID,
  person_id UUID,
  touchpoint_timestamp DateTime64(6, 'UTC'),
  campaign_name String,
  source_name String,
  medium_name String,
  content_name String,
  term_name String,
  referring_domain_name String,
  gclid_name String,
  fbclid_name String,
  gad_source_name String,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at Date DEFAULT today() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/noshard/posthog.marketing_touchpoints_preaggregated', '{replica}-{shard}', computed_at) ORDER BY (team_id, job_id, person_id, touchpoint_timestamp) PARTITION BY toYYYYMMDD(expires_at) TTL expires_at SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_person_group_membership (
  team_id Int64,
  group_type_index UInt8,
  group_key String,
  distinct_id String,
  first_seen SimpleAggregateFunction(min, DateTime64(6, 'UTC')),
  last_seen SimpleAggregateFunction(max, DateTime64(6, 'UTC')),
  INDEX idx_distinct_id distinct_id TYPE bloom_filter(0.01) GRANULARITY 1
) ENGINE = ReplicatedAggregatingMergeTree('/clickhouse/tables/{shard}/posthog.sharded_person_group_membership', '{replica}') ORDER BY (team_id, group_type_index, group_key, distinct_id) SETTINGS index_granularity = 8192, min_bytes_for_wide_part = 0, min_rows_for_wide_part = 0;
CREATE TABLE posthog.sharded_platform_alert_events (
  team_id Int64,
  configuration_id UUID,
  alert_id UUID,
  grouping_key String,
  evaluation_key String,
  kind LowCardinality(String),
  alert_name String,
  previous_state LowCardinality(String),
  state LowCardinality(String),
  episode_started_at Nullable(DateTime64(6, 'UTC')),
  value Nullable(Float64),
  labels Map(String, String),
  condition_snapshot String,
  source_config_snapshot String,
  source_detail String,
  query_duration_ms Nullable(UInt32),
  error_message String,
  consecutive_failures UInt32,
  muted_notification LowCardinality(String),
  occurred_at DateTime64(6, 'UTC'),
  source_kind LowCardinality(String),
  expires_at Date DEFAULT today() + toIntervalDay(90)
) ENGINE = ReplicatedMergeTree('/clickhouse/tables/noshard/posthog.platform_alert_events', '{replica}-{shard}') PRIMARY KEY (team_id, configuration_id, alert_id, occurred_at) ORDER BY (team_id, configuration_id, alert_id, occurred_at, evaluation_key) PARTITION BY toYYYYMM(occurred_at) TTL expires_at SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_series_values_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  time_window_end DateTime64(6, 'UTC'),
  series_key String,
  value Float64,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.series_values_preaggregated', '{replica}', computed_at) ORDER BY (team_id, job_id, series_key, time_window_start) PARTITION BY toYYYYMMDD(expires_at) TTL toDateTime(expires_at) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_usage_report_events_preagg (
  date Date,
  team_id Int64,
  person_mode LowCardinality(String),
  lib LowCardinality(String),
  event String,
  distinct_events_unique AggregateFunction(uniqExact, Tuple(UInt64, UInt64, UInt64)),
  event_count AggregateFunction(sum, UInt64)
) ENGINE = ReplicatedAggregatingMergeTree('/clickhouse/tables/{shard}/posthog.sharded_usage_report_events_preagg', '{replica}') ORDER BY (date, team_id, person_mode, lib, event) PARTITION BY date TTL date + toIntervalDay(14) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_warehouse_object_reads_daily (
  team_id Int64,
  day Date,
  read_kind Enum8('read'=1, 'refresh'=2),
  subject_kind Enum8('saved_query'=1, 'table'=2),
  subject_id String,
  workflow_id String,
  lc_kind LowCardinality(String),
  lc_product LowCardinality(String),
  lc_feature LowCardinality(String),
  lc_access_method LowCardinality(String),
  source LowCardinality(String),
  scene LowCardinality(String),
  has_user_id Bool,
  read_alone Bool,
  requests AggregateFunction(uniq, String),
  users AggregateFunction(uniq, Int64),
  read_count SimpleAggregateFunction(sum, UInt64),
  duration_ms_sum SimpleAggregateFunction(sum, UInt64),
  read_bytes_sum SimpleAggregateFunction(sum, UInt64),
  duration_ms_quantiles AggregateFunction(quantiles(0.5, 0.9), UInt64),
  read_bytes_quantiles AggregateFunction(quantiles(0.5, 0.9), UInt64),
  max_event_time SimpleAggregateFunction(max, DateTime)
) ENGINE = ReplicatedAggregatingMergeTree('/clickhouse/tables/noshard/posthog.warehouse_object_reads_daily', '{replica}-{shard}') ORDER BY (team_id, day, read_kind, subject_kind, subject_id, workflow_id, lc_kind, lc_product, lc_feature, lc_access_method, source, scene, has_user_id, read_alone) PARTITION BY toYYYYMMDD(day) TTL day + toIntervalDay(60) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_warehouse_object_reads_daily_staging (
  team_id Int64,
  day Date,
  read_kind Enum8('read'=1, 'refresh'=2),
  subject_kind Enum8('saved_query'=1, 'table'=2),
  subject_id String,
  workflow_id String,
  lc_kind LowCardinality(String),
  lc_product LowCardinality(String),
  lc_feature LowCardinality(String),
  lc_access_method LowCardinality(String),
  source LowCardinality(String),
  scene LowCardinality(String),
  has_user_id Bool,
  read_alone Bool,
  requests AggregateFunction(uniq, String),
  users AggregateFunction(uniq, Int64),
  read_count SimpleAggregateFunction(sum, UInt64),
  duration_ms_sum SimpleAggregateFunction(sum, UInt64),
  read_bytes_sum SimpleAggregateFunction(sum, UInt64),
  duration_ms_quantiles AggregateFunction(quantiles(0.5, 0.9), UInt64),
  read_bytes_quantiles AggregateFunction(quantiles(0.5, 0.9), UInt64),
  max_event_time SimpleAggregateFunction(max, DateTime)
) ENGINE = ReplicatedAggregatingMergeTree('/clickhouse/tables/noshard/posthog.sharded_warehouse_object_reads_daily_staging', '{replica}-{shard}') ORDER BY (team_id, day, read_kind, subject_kind, subject_id, workflow_id, lc_kind, lc_product, lc_feature, lc_access_method, source, scene, has_user_id, read_alone) PARTITION BY toYYYYMMDD(day) TTL day + toIntervalDay(60) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_web_bot_definition (
  id UInt64,
  parent_id UInt64,
  regexp String,
  keys Array(String),
  values Array(String)
) ENGINE = ReplicatedMergeTree('/clickhouse/tables/{shard}/posthog.sharded_web_bot_definition', '{replica}') ORDER BY (id) SETTINGS index_granularity = 8192;
CREATE TABLE posthog.sharded_web_bounces_dimensional_preaggregated (
  team_id Int64,
  job_id UUID,
  period_bucket DateTime,
  host String,
  device_type String,
  entry_pathname String,
  end_pathname String,
  browser String,
  os String,
  viewport_width Int64,
  viewport_height Int64,
  referring_domain String,
  utm_source String,
  utm_medium String,
  utm_campaign String,
  utm_term String,
  utm_content String,
  country_code String,
  city_name String,
  region_code String,
  region_name String,
  has_gclid Bool,
  has_gad_source_paid_search Bool,
  has_fbclid Bool,
  mat_metadata_backend Nullable(String),
  mat_metadata_loggedIn Nullable(Bool),
  channel_type LowCardinality(String),
  session_hosts Array(String),
  persons_uniq_state AggregateFunction(uniq, UUID),
  sessions_uniq_state AggregateFunction(uniq, String),
  pageviews_count_state AggregateFunction(sum, Int64),
  bounces_count_state AggregateFunction(sum, Int64),
  total_session_duration_state AggregateFunction(sum, Int64),
  total_session_count_state AggregateFunction(sum, Int64),
  bounce_eligible_sessions_state AggregateFunction(sum, Int64),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.web_bounces_dimensional_preaggregated', '{replica}', computed_at) PRIMARY KEY (team_id, job_id, period_bucket, host, device_type, entry_pathname, end_pathname, browser, os, viewport_width, viewport_height, referring_domain, utm_source, utm_medium, utm_campaign, utm_term, utm_content, country_code, city_name, region_code, region_name, has_gclid, has_gad_source_paid_search, has_fbclid, mat_metadata_backend, mat_metadata_loggedIn) ORDER BY (team_id, job_id, period_bucket, host, device_type, entry_pathname, end_pathname, browser, os, viewport_width, viewport_height, referring_domain, utm_source, utm_medium, utm_campaign, utm_term, utm_content, country_code, city_name, region_code, region_name, has_gclid, has_gad_source_paid_search, has_fbclid, mat_metadata_backend, mat_metadata_loggedIn, channel_type, session_hosts) PARTITION BY toYYYYMMDD(expires_at) TTL toDateTime(expires_at) SETTINGS allow_nullable_key = 1, index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_web_goals_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  action_id Int64,
  count_state AggregateFunction(sum, Int64),
  unique_persons_state AggregateFunction(uniq, UUID),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.web_goals_preaggregated', '{replica}', computed_at) ORDER BY (team_id, job_id, action_id, time_window_start) PARTITION BY toYYYYMMDD(expires_at) TTL toDateTime(expires_at) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_web_overview_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  uniq_users_state AggregateFunction(uniq, UUID),
  uniq_sessions_state AggregateFunction(uniq, String),
  sum_pageviews_state AggregateFunction(sum, Int64),
  avg_duration_state AggregateFunction(avg, Float64),
  avg_bounce_state AggregateFunction(avg, Int64),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.web_overview_preaggregated', '{replica}', computed_at) ORDER BY (team_id, job_id, time_window_start) PARTITION BY toYYYYMMDD(expires_at) TTL toDateTime(expires_at) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_web_sessions_dimensional_preaggregated (
  team_id Int64,
  job_id UUID,
  period_bucket DateTime,
  session_id_v7 UInt128,
  person_id UUID,
  start_timestamp DateTime64(6, 'UTC'),
  min_event_timestamp DateTime64(6, 'UTC'),
  max_event_timestamp DateTime64(6, 'UTC'),
  channel_type String,
  utm_source String,
  utm_medium String,
  utm_campaign String,
  utm_term String,
  utm_content String,
  referring_domain String,
  entry_pathname String,
  pageview_count UInt64,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.web_sessions_dimensional_preaggregated', '{replica}', computed_at) ORDER BY (team_id, job_id, person_id, start_timestamp, session_id_v7) PARTITION BY toYYYYMMDD(expires_at) TTL toDateTime(expires_at) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_web_stats_dimensional_preaggregated (
  team_id Int64,
  job_id UUID,
  period_bucket DateTime,
  host String,
  device_type String,
  pathname String,
  entry_pathname String,
  end_pathname String,
  browser String,
  os String,
  viewport_width Int64,
  viewport_height Int64,
  referring_domain String,
  utm_source String,
  utm_medium String,
  utm_campaign String,
  utm_term String,
  utm_content String,
  country_code String,
  city_name String,
  region_code String,
  region_name String,
  has_gclid Bool,
  has_gad_source_paid_search Bool,
  has_fbclid Bool,
  mat_metadata_backend Nullable(String),
  mat_metadata_loggedIn Nullable(Bool),
  channel_type LowCardinality(String),
  persons_uniq_state AggregateFunction(uniq, UUID),
  sessions_uniq_state AggregateFunction(uniq, String),
  pageviews_count_state AggregateFunction(sum, Int64),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.web_stats_dimensional_preaggregated', '{replica}', computed_at) PRIMARY KEY (team_id, job_id, period_bucket, host, device_type, pathname, entry_pathname, end_pathname, browser, os, viewport_width, viewport_height, referring_domain, utm_source, utm_medium, utm_campaign, utm_term, utm_content, country_code, city_name, region_code, region_name, has_gclid, has_gad_source_paid_search, has_fbclid, mat_metadata_backend, mat_metadata_loggedIn) ORDER BY (team_id, job_id, period_bucket, host, device_type, pathname, entry_pathname, end_pathname, browser, os, viewport_width, viewport_height, referring_domain, utm_source, utm_medium, utm_campaign, utm_term, utm_content, country_code, city_name, region_code, region_name, has_gclid, has_gad_source_paid_search, has_fbclid, mat_metadata_backend, mat_metadata_loggedIn, channel_type) PARTITION BY toYYYYMMDD(expires_at) TTL toDateTime(expires_at) SETTINGS allow_nullable_key = 1, index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_web_stats_frustration_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  breakdown_value String,
  sum_rage_clicks_state AggregateFunction(sum, Int64),
  sum_dead_clicks_state AggregateFunction(sum, Int64),
  sum_errors_state AggregateFunction(sum, Int64),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.web_stats_frustration_preaggregated', '{replica}', computed_at) ORDER BY (team_id, job_id, breakdown_value, time_window_start) PARTITION BY toYYYYMMDD(expires_at) TTL toDateTime(expires_at) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_web_stats_paths_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  breakdown_value String,
  uniq_users_state AggregateFunction(uniq, UUID),
  sum_pageviews_state AggregateFunction(sum, Int64),
  avg_bounce_state AggregateFunction(avg, Nullable(Float64)),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.web_stats_paths_preaggregated', '{replica}', computed_at) ORDER BY (team_id, job_id, breakdown_value, time_window_start) PARTITION BY toYYYYMMDD(expires_at) TTL toDateTime(expires_at) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_web_stats_paths_preaggregated_pathkey (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  breakdown_value String,
  uniq_users_state AggregateFunction(uniq, UUID),
  sum_pageviews_state AggregateFunction(sum, Int64),
  avg_bounce_state AggregateFunction(avg, Nullable(Float64)),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.web_stats_paths_preaggregated_pathkey', '{replica}', computed_at) ORDER BY (team_id, time_window_start, breakdown_value, job_id) PARTITION BY toYYYYMMDD(expires_at) TTL toDateTime(expires_at) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_web_stats_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  breakdown_by String,
  breakdown_value String,
  uniq_users_state AggregateFunction(uniq, UUID),
  sum_pageviews_state AggregateFunction(sum, Int64),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.web_stats_preaggregated', '{replica}', computed_at) ORDER BY (team_id, job_id, breakdown_by, time_window_start, breakdown_value) PARTITION BY toYYYYMMDD(expires_at) TTL toDateTime(expires_at) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.sharded_web_vitals_paths_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  path String,
  inp_quantiles_state AggregateFunction(quantiles(0.75, 0.9, 0.99), Float64),
  lcp_quantiles_state AggregateFunction(quantiles(0.75, 0.9, 0.99), Float64),
  cls_quantiles_state AggregateFunction(quantiles(0.75, 0.9, 0.99), Float64),
  fcp_quantiles_state AggregateFunction(quantiles(0.75, 0.9, 0.99), Float64),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = ReplicatedReplacingMergeTree('/clickhouse/tables/{shard}/posthog.web_vitals_paths_preaggregated', '{replica}', computed_at) ORDER BY (team_id, job_id, time_window_start, path) PARTITION BY toYYYYMMDD(expires_at) TTL toDateTime(expires_at) SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1;
CREATE TABLE posthog.warehouse_object_reads_daily (
  team_id Int64,
  day Date,
  read_kind Enum8('read'=1, 'refresh'=2),
  subject_kind Enum8('saved_query'=1, 'table'=2),
  subject_id String,
  workflow_id String,
  lc_kind LowCardinality(String),
  lc_product LowCardinality(String),
  lc_feature LowCardinality(String),
  lc_access_method LowCardinality(String),
  source LowCardinality(String),
  scene LowCardinality(String),
  has_user_id Bool,
  read_alone Bool,
  requests AggregateFunction(uniq, String),
  users AggregateFunction(uniq, Int64),
  read_count SimpleAggregateFunction(sum, UInt64),
  duration_ms_sum SimpleAggregateFunction(sum, UInt64),
  read_bytes_sum SimpleAggregateFunction(sum, UInt64),
  duration_ms_quantiles AggregateFunction(quantiles(0.5, 0.9), UInt64),
  read_bytes_quantiles AggregateFunction(quantiles(0.5, 0.9), UInt64),
  max_event_time SimpleAggregateFunction(max, DateTime)
) ENGINE = Distributed('aux', 'posthog', 'sharded_warehouse_object_reads_daily');
CREATE TABLE posthog.web_bot_definition (
  id UInt64,
  parent_id UInt64,
  regexp String,
  keys Array(String),
  values Array(String)
) ENGINE = Distributed('aux', 'posthog', 'sharded_web_bot_definition', sipHash64(id));
CREATE TABLE posthog.web_bounces_dimensional_preaggregated (
  team_id Int64,
  job_id UUID,
  period_bucket DateTime,
  host String,
  device_type String,
  entry_pathname String,
  end_pathname String,
  browser String,
  os String,
  viewport_width Int64,
  viewport_height Int64,
  referring_domain String,
  utm_source String,
  utm_medium String,
  utm_campaign String,
  utm_term String,
  utm_content String,
  country_code String,
  city_name String,
  region_code String,
  region_name String,
  has_gclid Bool,
  has_gad_source_paid_search Bool,
  has_fbclid Bool,
  mat_metadata_backend Nullable(String),
  mat_metadata_loggedIn Nullable(Bool),
  channel_type LowCardinality(String),
  session_hosts Array(String),
  persons_uniq_state AggregateFunction(uniq, UUID),
  sessions_uniq_state AggregateFunction(uniq, String),
  pageviews_count_state AggregateFunction(sum, Int64),
  bounces_count_state AggregateFunction(sum, Int64),
  total_session_duration_state AggregateFunction(sum, Int64),
  total_session_count_state AggregateFunction(sum, Int64),
  bounce_eligible_sessions_state AggregateFunction(sum, Int64),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_web_bounces_dimensional_preaggregated', sipHash64(job_id));
CREATE TABLE posthog.web_goals_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  action_id Int64,
  count_state AggregateFunction(sum, Int64),
  unique_persons_state AggregateFunction(uniq, UUID),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_web_goals_preaggregated', sipHash64(job_id));
CREATE TABLE posthog.web_sessions_dimensional_preaggregated (
  team_id Int64,
  job_id UUID,
  period_bucket DateTime,
  session_id_v7 UInt128,
  person_id UUID,
  start_timestamp DateTime64(6, 'UTC'),
  min_event_timestamp DateTime64(6, 'UTC'),
  max_event_timestamp DateTime64(6, 'UTC'),
  channel_type String,
  utm_source String,
  utm_medium String,
  utm_campaign String,
  utm_term String,
  utm_content String,
  referring_domain String,
  entry_pathname String,
  pageview_count UInt64,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_web_sessions_dimensional_preaggregated', cityHash64(person_id));
CREATE TABLE posthog.web_stats_dimensional_preaggregated (
  team_id Int64,
  job_id UUID,
  period_bucket DateTime,
  host String,
  device_type String,
  pathname String,
  entry_pathname String,
  end_pathname String,
  browser String,
  os String,
  viewport_width Int64,
  viewport_height Int64,
  referring_domain String,
  utm_source String,
  utm_medium String,
  utm_campaign String,
  utm_term String,
  utm_content String,
  country_code String,
  city_name String,
  region_code String,
  region_name String,
  has_gclid Bool,
  has_gad_source_paid_search Bool,
  has_fbclid Bool,
  mat_metadata_backend Nullable(String),
  mat_metadata_loggedIn Nullable(Bool),
  channel_type LowCardinality(String),
  persons_uniq_state AggregateFunction(uniq, UUID),
  sessions_uniq_state AggregateFunction(uniq, String),
  pageviews_count_state AggregateFunction(sum, Int64),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_web_stats_dimensional_preaggregated', sipHash64(job_id));
CREATE TABLE posthog.web_stats_frustration_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  breakdown_value String,
  sum_rage_clicks_state AggregateFunction(sum, Int64),
  sum_dead_clicks_state AggregateFunction(sum, Int64),
  sum_errors_state AggregateFunction(sum, Int64),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_web_stats_frustration_preaggregated', sipHash64(job_id));
CREATE TABLE posthog.web_stats_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  breakdown_by String,
  breakdown_value String,
  uniq_users_state AggregateFunction(uniq, UUID),
  sum_pageviews_state AggregateFunction(sum, Int64),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_web_stats_preaggregated', sipHash64(job_id));
CREATE TABLE posthog.web_vitals_paths_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  path String,
  inp_quantiles_state AggregateFunction(quantiles(0.75, 0.9, 0.99), Float64),
  lcp_quantiles_state AggregateFunction(quantiles(0.75, 0.9, 0.99), Float64),
  cls_quantiles_state AggregateFunction(quantiles(0.75, 0.9, 0.99), Float64),
  fcp_quantiles_state AggregateFunction(quantiles(0.75, 0.9, 0.99), Float64),
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_web_vitals_paths_preaggregated', sipHash64(job_id));
CREATE TABLE posthog.writable_error_tracking_fingerprint_issue_state (
  team_id Int64,
  fingerprint String,
  issue_id UUID,
  issue_name Nullable(String),
  issue_description Nullable(String),
  issue_status String,
  issue_severity Nullable(String),
  assigned_user_id Nullable(Int64),
  assigned_role_id Nullable(UUID),
  first_seen DateTime64(3, 'UTC'),
  is_deleted Int8,
  version Int64,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('aux', 'posthog', 'raw_error_tracking_fingerprint_issue_state');
CREATE TABLE posthog.writable_query_log_archive_v3 (
  initial_query_start_time DateTime64(6, 'UTC'),
  team_id Int64,
  initial_query_id String,
  is_initial_query SimpleAggregateFunction(max, UInt8),
  hostname SimpleAggregateFunction(max, LowCardinality(String)),
  user SimpleAggregateFunction(max, LowCardinality(String)),
  type SimpleAggregateFunction(max, Enum8('QueryStart'=1, 'QueryFinish'=2, 'ExceptionBeforeStart'=3, 'ExceptionWhileProcessing'=4)),
  event_time_microseconds SimpleAggregateFunction(max, DateTime64(6, 'UTC')),
  query_duration_ms SimpleAggregateFunction(max, UInt64),
  read_rows SimpleAggregateFunction(sum, UInt64),
  read_bytes SimpleAggregateFunction(sum, UInt64),
  written_rows SimpleAggregateFunction(sum, UInt64),
  written_bytes SimpleAggregateFunction(sum, UInt64),
  result_rows SimpleAggregateFunction(sum, UInt64),
  result_bytes SimpleAggregateFunction(sum, UInt64),
  memory_usage SimpleAggregateFunction(max, UInt64),
  memory_usage_sum SimpleAggregateFunction(sum, UInt64),
  peak_threads_usage SimpleAggregateFunction(sum, UInt64),
  execution_count SimpleAggregateFunction(sum, UInt64),
  current_database SimpleAggregateFunction(max, LowCardinality(String)),
  query SimpleAggregateFunction(max, String),
  normalized_query_hash SimpleAggregateFunction(max, UInt64),
  query_kind_by_root SimpleAggregateFunction(max, Tuple(UInt8, String)),
  tables SimpleAggregateFunction(max, Array(String)),
  exception_code SimpleAggregateFunction(max, Int32),
  exception SimpleAggregateFunction(max, String),
  stack_trace SimpleAggregateFunction(max, String),
  ProfileEvents_SelectedRows SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_SelectedBytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_RealTimeMicroseconds SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_OSCPUVirtualTimeMicroseconds SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_UserTimeMicroseconds SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_SystemTimeMicroseconds SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_SelectedParts SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_SelectedMarks SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_NetworkReceiveBytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_NetworkSendBytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_ReadBufferFromFileDescriptorReadBytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_WriteBufferFromFileDescriptorWriteBytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3Clients SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3DeleteObjects SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3CopyObject SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3ListObjects SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3HeadObject SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3GetObjectAttributes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3CreateMultipartUpload SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3UploadPartCopy SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3UploadPart SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3AbortMultipartUpload SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3CompleteMultipartUpload SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3PutObject SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_S3GetObject SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_ReadBufferFromS3Bytes SimpleAggregateFunction(sum, UInt64),
  ProfileEvents_WriteBufferFromS3Bytes SimpleAggregateFunction(sum, UInt64),
  lc_org_id SimpleAggregateFunction(max, String),
  lc_user_id SimpleAggregateFunction(max, Int64),
  lc_session_id SimpleAggregateFunction(max, String),
  lc_is_impersonated SimpleAggregateFunction(max, Bool),
  lc_workflow SimpleAggregateFunction(max, LowCardinality(String)),
  lc_kind SimpleAggregateFunction(max, LowCardinality(String)),
  lc_id SimpleAggregateFunction(max, String),
  lc_route_id SimpleAggregateFunction(max, String),
  lc_access_method SimpleAggregateFunction(max, LowCardinality(String)),
  lc_api_key_label SimpleAggregateFunction(max, String),
  lc_api_key_mask SimpleAggregateFunction(max, String),
  lc_query_type SimpleAggregateFunction(max, LowCardinality(String)),
  lc_product SimpleAggregateFunction(max, LowCardinality(String)),
  lc_chargeable SimpleAggregateFunction(max, Bool),
  lc_name SimpleAggregateFunction(max, String),
  lc_request_name SimpleAggregateFunction(max, String),
  lc_client_query_id SimpleAggregateFunction(max, String),
  lc_dashboard_id SimpleAggregateFunction(max, Int64),
  lc_insight_id SimpleAggregateFunction(max, Int64),
  lc_cohort_id SimpleAggregateFunction(max, Int64),
  lc_batch_export_id SimpleAggregateFunction(max, String),
  lc_experiment_id SimpleAggregateFunction(max, Int64),
  lc_experiment_feature_flag_key SimpleAggregateFunction(max, String),
  lc_alert_config_id SimpleAggregateFunction(max, String),
  lc_feature SimpleAggregateFunction(max, LowCardinality(String)),
  lc_table_id SimpleAggregateFunction(max, String),
  lc_warehouse_query SimpleAggregateFunction(max, Bool),
  lc_person_on_events_mode SimpleAggregateFunction(max, LowCardinality(String)),
  lc_service_name SimpleAggregateFunction(max, LowCardinality(String)),
  lc_workload SimpleAggregateFunction(max, LowCardinality(String)),
  lc_query__kind SimpleAggregateFunction(max, LowCardinality(String)),
  lc_query__query SimpleAggregateFunction(max, String),
  lc_query SimpleAggregateFunction(max, String),
  lc_modifiers SimpleAggregateFunction(max, String),
  lc_temporal__workflow_namespace SimpleAggregateFunction(max, LowCardinality(String)),
  lc_temporal__workflow_type SimpleAggregateFunction(max, LowCardinality(String)),
  lc_temporal__workflow_id SimpleAggregateFunction(max, String),
  lc_temporal__workflow_run_id SimpleAggregateFunction(max, String),
  lc_temporal__activity_type SimpleAggregateFunction(max, LowCardinality(String)),
  lc_temporal__activity_id SimpleAggregateFunction(max, String),
  lc_temporal__attempt SimpleAggregateFunction(max, Int64),
  lc_dagster__job_name SimpleAggregateFunction(max, LowCardinality(String)),
  lc_dagster__run_id SimpleAggregateFunction(max, String),
  lc_dagster__owner SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_name SimpleAggregateFunction(max, String),
  lc_experiment_metric_name SimpleAggregateFunction(max, String),
  lc_experiment_execution_path SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_metric_type SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_funnel_order_type SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_exposures_path SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_metric_events_path SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_query_surface SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_precompute_table SimpleAggregateFunction(max, String),
  lc_experiment_query_group_id SimpleAggregateFunction(max, String),
  lc_experiment_precompute_skip_reason SimpleAggregateFunction(max, LowCardinality(String)),
  lc_experiment_scan_date_from SimpleAggregateFunction(max, String),
  lc_experiment_scan_date_to SimpleAggregateFunction(max, String),
  lc_precompute_window_start SimpleAggregateFunction(max, String),
  lc_precompute_window_end SimpleAggregateFunction(max, String),
  lc_plan_fingerprint SimpleAggregateFunction(max, String),
  lc_estimated_rows SimpleAggregateFunction(max, Int64),
  lc_estimated_bytes SimpleAggregateFunction(max, Int64),
  log_comment SimpleAggregateFunction(max, String)
) ENGINE = Distributed('ops', 'posthog', 'query_log_archive_v3_buffer');
CREATE MATERIALIZED VIEW posthog.email_status_events_mv TO posthog.email_status_events_data (team_id Int64, message_id UUID, status LowCardinality(String), version UInt64, created_at DateTime64(6, 'UTC'), status_at DateTime64(6, 'UTC'), reason String, recipient String, function_id String, sending_domain LowCardinality(String), scheduled_at Nullable(DateTime64(6, 'UTC')), provider_message_id String, _timestamp Nullable(DateTime), _offset UInt64, _partition UInt64) AS SELECT
  team_id,
  message_id,
  status,
  version,
  created_at,
  status_at,
  reason,
  recipient,
  function_id,
  sending_domain,
  scheduled_at,
  provider_message_id,
  _timestamp,
  _offset,
  _partition
FROM posthog.kafka_email_status_events;
CREATE MATERIALIZED VIEW posthog.email_status_mv TO posthog.email_status_data (team_id Int64, message_id UUID, status LowCardinality(String), version UInt64, created_at DateTime64(6, 'UTC'), status_at DateTime64(6, 'UTC'), reason String, _timestamp Nullable(DateTime), _offset UInt64, _partition UInt64) AS SELECT
  team_id,
  message_id,
  status,
  version,
  created_at,
  status_at,
  reason,
  _timestamp,
  _offset,
  _partition
FROM posthog.kafka_email_status
WHERE status NOT IN ('opened', 'clicked');
CREATE MATERIALIZED VIEW posthog.hog_invocation_results_mv TO posthog.hog_invocation_results_data (team_id Int64, function_kind LowCardinality(String), function_id String, invocation_id String, parent_run_id String, status LowCardinality(String), attempts UInt8, is_retry UInt8, scheduled_at DateTime64(6, 'UTC'), first_scheduled_at DateTime64(6, 'UTC'), started_at Nullable(DateTime64(6, 'UTC')), finished_at Nullable(DateTime64(6, 'UTC')), duration_ms Nullable(UInt32), error_kind LowCardinality(String), error_message String, event_uuid String, distinct_id String, person_id String, invocation_globals String, version UInt64, is_deleted UInt8, _timestamp Nullable(DateTime), _offset UInt64, _partition UInt64) AS SELECT
  team_id,
  function_kind,
  function_id,
  invocation_id,
  parent_run_id,
  status,
  attempts,
  is_retry,
  scheduled_at,
  if(
    first_scheduled_at = toDateTime64('1970-01-01 00:00:00', 6, 'UTC'),
    scheduled_at,
    first_scheduled_at
  ) AS first_scheduled_at,
  started_at,
  finished_at,
  duration_ms,
  error_kind,
  error_message,
  event_uuid,
  distinct_id,
  person_id,
  invocation_globals,
  version,
  is_deleted,
  _timestamp,
  _offset,
  _partition
FROM posthog.kafka_hog_invocation_results;
CREATE MATERIALIZED VIEW posthog.ingestion_warnings_v2_mv TO posthog.ingestion_warnings_v2 (team_id Int64, source LowCardinality(String), type String, details String, timestamp DateTime64(6, 'UTC'), _timestamp Nullable(DateTime), _offset UInt64, _partition UInt64) AS SELECT
  team_id,
  source,
  type,
  details,
  timestamp,
  _timestamp,
  _offset,
  _partition
FROM posthog.kafka_ingestion_warnings_v2;
CREATE MATERIALIZED VIEW posthog.message_assets_mv TO posthog.message_assets_data (team_id Int64, function_kind LowCardinality(String), function_id String, parent_run_id String, invocation_id String, action_id String, kind LowCardinality(String), distinct_id String, person_id String, recipient String, subject String, status LowCardinality(String), sent_at DateTime64(6, 'UTC'), version UInt64, is_deleted UInt8, html String, _timestamp Nullable(DateTime), _offset UInt64, _partition UInt64) AS SELECT
  team_id,
  function_kind,
  function_id,
  parent_run_id,
  invocation_id,
  action_id,
  kind,
  distinct_id,
  person_id,
  recipient,
  subject,
  status,
  sent_at,
  version,
  is_deleted,
  html,
  _timestamp,
  _offset,
  _partition
FROM posthog.kafka_message_assets;
CREATE MATERIALIZED VIEW posthog.ops_query_log_archive_v3_mv TO posthog.writable_query_log_archive_v3 (initial_query_start_time DateTime64(6, 'UTC'), team_id Int64, initial_query_id String, is_initial_query SimpleAggregateFunction(max, UInt8), hostname SimpleAggregateFunction(max, LowCardinality(String)), user SimpleAggregateFunction(max, LowCardinality(String)), type SimpleAggregateFunction(max, Enum8('QueryStart'=1, 'QueryFinish'=2, 'ExceptionBeforeStart'=3, 'ExceptionWhileProcessing'=4)), event_time_microseconds SimpleAggregateFunction(max, DateTime64(6, 'UTC')), query_duration_ms SimpleAggregateFunction(max, UInt64), read_rows SimpleAggregateFunction(sum, UInt64), read_bytes SimpleAggregateFunction(sum, UInt64), written_rows SimpleAggregateFunction(sum, UInt64), written_bytes SimpleAggregateFunction(sum, UInt64), result_rows SimpleAggregateFunction(sum, UInt64), result_bytes SimpleAggregateFunction(sum, UInt64), memory_usage SimpleAggregateFunction(max, UInt64), memory_usage_sum SimpleAggregateFunction(sum, UInt64), peak_threads_usage SimpleAggregateFunction(sum, UInt64), execution_count SimpleAggregateFunction(sum, UInt64), current_database SimpleAggregateFunction(max, LowCardinality(String)), query SimpleAggregateFunction(max, String), normalized_query_hash SimpleAggregateFunction(max, UInt64), query_kind_by_root SimpleAggregateFunction(max, Tuple(UInt8, String)), tables SimpleAggregateFunction(max, Array(String)), exception_code SimpleAggregateFunction(max, Int32), exception SimpleAggregateFunction(max, String), stack_trace SimpleAggregateFunction(max, String), ProfileEvents_SelectedRows SimpleAggregateFunction(sum, UInt64), ProfileEvents_SelectedBytes SimpleAggregateFunction(sum, UInt64), ProfileEvents_RealTimeMicroseconds SimpleAggregateFunction(sum, UInt64), ProfileEvents_OSCPUVirtualTimeMicroseconds SimpleAggregateFunction(sum, UInt64), ProfileEvents_UserTimeMicroseconds SimpleAggregateFunction(sum, UInt64), ProfileEvents_SystemTimeMicroseconds SimpleAggregateFunction(sum, UInt64), ProfileEvents_SelectedParts SimpleAggregateFunction(sum, UInt64), ProfileEvents_SelectedMarks SimpleAggregateFunction(sum, UInt64), ProfileEvents_NetworkReceiveBytes SimpleAggregateFunction(sum, UInt64), ProfileEvents_NetworkSendBytes SimpleAggregateFunction(sum, UInt64), ProfileEvents_ReadBufferFromFileDescriptorReadBytes SimpleAggregateFunction(sum, UInt64), ProfileEvents_WriteBufferFromFileDescriptorWriteBytes SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3Clients SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3DeleteObjects SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3CopyObject SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3ListObjects SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3HeadObject SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3GetObjectAttributes SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3CreateMultipartUpload SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3UploadPartCopy SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3UploadPart SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3AbortMultipartUpload SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3CompleteMultipartUpload SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3PutObject SimpleAggregateFunction(sum, UInt64), ProfileEvents_S3GetObject SimpleAggregateFunction(sum, UInt64), ProfileEvents_ReadBufferFromS3Bytes SimpleAggregateFunction(sum, UInt64), ProfileEvents_WriteBufferFromS3Bytes SimpleAggregateFunction(sum, UInt64), lc_org_id SimpleAggregateFunction(max, String), lc_user_id SimpleAggregateFunction(max, Int64), lc_session_id SimpleAggregateFunction(max, String), lc_is_impersonated SimpleAggregateFunction(max, Bool), lc_workflow SimpleAggregateFunction(max, LowCardinality(String)), lc_kind SimpleAggregateFunction(max, LowCardinality(String)), lc_id SimpleAggregateFunction(max, String), lc_route_id SimpleAggregateFunction(max, String), lc_access_method SimpleAggregateFunction(max, LowCardinality(String)), lc_api_key_label SimpleAggregateFunction(max, String), lc_api_key_mask SimpleAggregateFunction(max, String), lc_query_type SimpleAggregateFunction(max, LowCardinality(String)), lc_product SimpleAggregateFunction(max, LowCardinality(String)), lc_chargeable SimpleAggregateFunction(max, Bool), lc_name SimpleAggregateFunction(max, String), lc_request_name SimpleAggregateFunction(max, String), lc_client_query_id SimpleAggregateFunction(max, String), lc_dashboard_id SimpleAggregateFunction(max, Int64), lc_insight_id SimpleAggregateFunction(max, Int64), lc_cohort_id SimpleAggregateFunction(max, Int64), lc_batch_export_id SimpleAggregateFunction(max, String), lc_experiment_id SimpleAggregateFunction(max, Int64), lc_experiment_feature_flag_key SimpleAggregateFunction(max, String), lc_alert_config_id SimpleAggregateFunction(max, String), lc_feature SimpleAggregateFunction(max, LowCardinality(String)), lc_table_id SimpleAggregateFunction(max, String), lc_warehouse_query SimpleAggregateFunction(max, Bool), lc_person_on_events_mode SimpleAggregateFunction(max, LowCardinality(String)), lc_service_name SimpleAggregateFunction(max, LowCardinality(String)), lc_workload SimpleAggregateFunction(max, LowCardinality(String)), lc_query__kind SimpleAggregateFunction(max, LowCardinality(String)), lc_query__query SimpleAggregateFunction(max, String), lc_query SimpleAggregateFunction(max, String), lc_modifiers SimpleAggregateFunction(max, String), lc_temporal__workflow_namespace SimpleAggregateFunction(max, LowCardinality(String)), lc_temporal__workflow_type SimpleAggregateFunction(max, LowCardinality(String)), lc_temporal__workflow_id SimpleAggregateFunction(max, String), lc_temporal__workflow_run_id SimpleAggregateFunction(max, String), lc_temporal__activity_type SimpleAggregateFunction(max, LowCardinality(String)), lc_temporal__activity_id SimpleAggregateFunction(max, String), lc_temporal__attempt SimpleAggregateFunction(max, Int64), lc_dagster__job_name SimpleAggregateFunction(max, LowCardinality(String)), lc_dagster__run_id SimpleAggregateFunction(max, String), lc_dagster__owner SimpleAggregateFunction(max, LowCardinality(String)), lc_experiment_name SimpleAggregateFunction(max, String), lc_experiment_metric_name SimpleAggregateFunction(max, String), lc_experiment_execution_path SimpleAggregateFunction(max, LowCardinality(String)), lc_experiment_metric_type SimpleAggregateFunction(max, LowCardinality(String)), lc_experiment_funnel_order_type SimpleAggregateFunction(max, LowCardinality(String)), lc_experiment_exposures_path SimpleAggregateFunction(max, LowCardinality(String)), lc_experiment_metric_events_path SimpleAggregateFunction(max, LowCardinality(String)), lc_experiment_query_surface SimpleAggregateFunction(max, LowCardinality(String)), lc_experiment_precompute_table SimpleAggregateFunction(max, String), lc_experiment_query_group_id SimpleAggregateFunction(max, String), lc_experiment_precompute_skip_reason SimpleAggregateFunction(max, LowCardinality(String)), lc_experiment_scan_date_from SimpleAggregateFunction(max, String), lc_experiment_scan_date_to SimpleAggregateFunction(max, String), lc_precompute_window_start SimpleAggregateFunction(max, String), lc_precompute_window_end SimpleAggregateFunction(max, String), lc_plan_fingerprint SimpleAggregateFunction(max, String), lc_estimated_rows SimpleAggregateFunction(max, Int64), lc_estimated_bytes SimpleAggregateFunction(max, Int64), log_comment SimpleAggregateFunction(max, String)) AS WITH
  JSONExtract(ql.log_comment, 'Tuple(team_id Int64, org_id String, user_id Int64, session_id String, is_impersonated Bool, workflow String, kind String, id String, route_id String, access_method String, api_key_label String, api_key_mask String, query_type String, product String, chargeable Bool, name String, request_name String, client_query_id String, dashboard_id Int64, insight_id Int64, cohort_id Int64, batch_export_id String, experiment_id Int64, experiment_feature_flag_key String, alert_config_id String, feature String, table_id String, warehouse_query Bool, person_on_events_mode String, service_name String, workload String, experiment_name String, experiment_metric_name String, experiment_execution_path String, experiment_metric_type String, experiment_funnel_order_type String, experiment_exposures_path String, experiment_metric_events_path String, experiment_query_surface String, experiment_precompute_table String, experiment_query_group_id String, experiment_precompute_skip_reason String, experiment_scan_date_from String, experiment_scan_date_to String, precompute_window_start String, precompute_window_end String, plan_fingerprint String, estimated_rows Int64, estimated_bytes Int64, temporal Tuple(workflow_namespace String, workflow_type String, workflow_id String, workflow_run_id String, activity_type String, activity_id String, attempt Int64), dagster Tuple(job_name String, run_id String, tags Tuple(owner String)), query Tuple(kind String, query String, source Tuple(kind String, query String)))') AS lc
SELECT
  if(
    empty(ql.initial_query_id),
    ql.query_start_time_microseconds,
    ql.initial_query_start_time_microseconds
  ) AS initial_query_start_time,
  lc.team_id AS team_id,
  if(empty(ql.initial_query_id), ql.query_id, ql.initial_query_id) AS initial_query_id,
  ql.is_initial_query AS is_initial_query,
  if(ql.is_initial_query, ql.hostname, '') AS hostname,
  ql.user AS user,
  ql.type AS type,
  ql.event_time_microseconds AS event_time_microseconds,
  if(ql.is_initial_query, ql.query_duration_ms, 0) AS query_duration_ms,
  if(ql.is_initial_query, ql.read_rows, 0) AS read_rows,
  if(ql.is_initial_query, ql.read_bytes, 0) AS read_bytes,
  if(ql.is_initial_query, ql.written_rows, 0) AS written_rows,
  if(ql.is_initial_query, ql.written_bytes, 0) AS written_bytes,
  if(ql.is_initial_query, ql.result_rows, 0) AS result_rows,
  if(ql.is_initial_query, ql.result_bytes, 0) AS result_bytes,
  ql.memory_usage AS memory_usage,
  ql.memory_usage AS memory_usage_sum,
  ql.peak_threads_usage AS peak_threads_usage,
  1 AS execution_count,
  ql.current_database AS current_database,
  if(ql.is_initial_query, ql.query, '') AS query,
  if(ql.is_initial_query, ql.normalized_query_hash, 0) AS normalized_query_hash,
  tuple(ql.is_initial_query, ql.query_kind) AS query_kind_by_root,
  if(ql.is_initial_query, ql.tables, []) AS tables,
  if(ql.is_initial_query, ql.exception_code, 0) AS exception_code,
  if(ql.is_initial_query, ql.exception, '') AS exception,
  if(ql.is_initial_query, ql.stack_trace, '') AS stack_trace,
  if(ql.is_initial_query, ql.ProfileEvents['SelectedRows'], 0) AS ProfileEvents_SelectedRows,
  if(ql.is_initial_query, ql.ProfileEvents['SelectedBytes'], 0) AS ProfileEvents_SelectedBytes,
  ql.ProfileEvents['RealTimeMicroseconds'] AS ProfileEvents_RealTimeMicroseconds,
  ql.ProfileEvents['OSCPUVirtualTimeMicroseconds'] AS ProfileEvents_OSCPUVirtualTimeMicroseconds,
  ql.ProfileEvents['UserTimeMicroseconds'] AS ProfileEvents_UserTimeMicroseconds,
  ql.ProfileEvents['SystemTimeMicroseconds'] AS ProfileEvents_SystemTimeMicroseconds,
  ql.ProfileEvents['SelectedParts'] AS ProfileEvents_SelectedParts,
  ql.ProfileEvents['SelectedMarks'] AS ProfileEvents_SelectedMarks,
  ql.ProfileEvents['NetworkReceiveBytes'] AS ProfileEvents_NetworkReceiveBytes,
  ql.ProfileEvents['NetworkSendBytes'] AS ProfileEvents_NetworkSendBytes,
  ql.ProfileEvents['ReadBufferFromFileDescriptorReadBytes'] AS ProfileEvents_ReadBufferFromFileDescriptorReadBytes,
  ql.ProfileEvents['WriteBufferFromFileDescriptorWriteBytes'] AS ProfileEvents_WriteBufferFromFileDescriptorWriteBytes,
  ql.ProfileEvents['S3Clients'] AS ProfileEvents_S3Clients,
  ql.ProfileEvents['S3DeleteObjects'] AS ProfileEvents_S3DeleteObjects,
  ql.ProfileEvents['S3CopyObject'] AS ProfileEvents_S3CopyObject,
  ql.ProfileEvents['S3ListObjects'] AS ProfileEvents_S3ListObjects,
  ql.ProfileEvents['S3HeadObject'] AS ProfileEvents_S3HeadObject,
  ql.ProfileEvents['S3GetObjectAttributes'] AS ProfileEvents_S3GetObjectAttributes,
  ql.ProfileEvents['S3CreateMultipartUpload'] AS ProfileEvents_S3CreateMultipartUpload,
  ql.ProfileEvents['S3UploadPartCopy'] AS ProfileEvents_S3UploadPartCopy,
  ql.ProfileEvents['S3UploadPart'] AS ProfileEvents_S3UploadPart,
  ql.ProfileEvents['S3AbortMultipartUpload'] AS ProfileEvents_S3AbortMultipartUpload,
  ql.ProfileEvents['S3CompleteMultipartUpload'] AS ProfileEvents_S3CompleteMultipartUpload,
  ql.ProfileEvents['S3PutObject'] AS ProfileEvents_S3PutObject,
  ql.ProfileEvents['S3GetObject'] AS ProfileEvents_S3GetObject,
  ql.ProfileEvents['ReadBufferFromS3Bytes'] AS ProfileEvents_ReadBufferFromS3Bytes,
  ql.ProfileEvents['WriteBufferFromS3Bytes'] AS ProfileEvents_WriteBufferFromS3Bytes,
  lc.org_id AS lc_org_id,
  lc.user_id AS lc_user_id,
  lc.session_id AS lc_session_id,
  lc.is_impersonated AS lc_is_impersonated,
  lc.workflow AS lc_workflow,
  lc.kind AS lc_kind,
  lc.id AS lc_id,
  lc.route_id AS lc_route_id,
  lc.access_method AS lc_access_method,
  lc.api_key_label AS lc_api_key_label,
  lc.api_key_mask AS lc_api_key_mask,
  lc.query_type AS lc_query_type,
  lc.product AS lc_product,
  lc.chargeable AS lc_chargeable,
  lc.name AS lc_name,
  lc.request_name AS lc_request_name,
  lc.client_query_id AS lc_client_query_id,
  lc.dashboard_id AS lc_dashboard_id,
  lc.insight_id AS lc_insight_id,
  lc.cohort_id AS lc_cohort_id,
  lc.batch_export_id AS lc_batch_export_id,
  lc.experiment_id AS lc_experiment_id,
  lc.experiment_feature_flag_key AS lc_experiment_feature_flag_key,
  lc.alert_config_id AS lc_alert_config_id,
  lc.feature AS lc_feature,
  lc.table_id AS lc_table_id,
  lc.warehouse_query AS lc_warehouse_query,
  lc.person_on_events_mode AS lc_person_on_events_mode,
  lc.service_name AS lc_service_name,
  lc.workload AS lc_workload,
  if(notEmpty(lc.query.source.kind), lc.query.source.kind, lc.query.kind) AS lc_query__kind,
  if(
    ql.is_initial_query,
    if(notEmpty(lc.query.source.kind), lc.query.source.query, lc.query.query),
    ''
  ) AS lc_query__query,
  if(ql.is_initial_query, JSONExtractRaw(ql.log_comment, 'query'), '') AS lc_query,
  if(ql.is_initial_query, JSONExtractRaw(ql.log_comment, 'modifiers'), '') AS lc_modifiers,
  lc.temporal.workflow_namespace AS lc_temporal__workflow_namespace,
  lc.temporal.workflow_type AS lc_temporal__workflow_type,
  lc.temporal.workflow_id AS lc_temporal__workflow_id,
  lc.temporal.workflow_run_id AS lc_temporal__workflow_run_id,
  lc.temporal.activity_type AS lc_temporal__activity_type,
  lc.temporal.activity_id AS lc_temporal__activity_id,
  lc.temporal.attempt AS lc_temporal__attempt,
  lc.dagster.job_name AS lc_dagster__job_name,
  lc.dagster.run_id AS lc_dagster__run_id,
  lc.dagster.tags.owner AS lc_dagster__owner,
  lc.experiment_name AS lc_experiment_name,
  lc.experiment_metric_name AS lc_experiment_metric_name,
  lc.experiment_execution_path AS lc_experiment_execution_path,
  lc.experiment_metric_type AS lc_experiment_metric_type,
  lc.experiment_funnel_order_type AS lc_experiment_funnel_order_type,
  lc.experiment_exposures_path AS lc_experiment_exposures_path,
  lc.experiment_metric_events_path AS lc_experiment_metric_events_path,
  lc.experiment_query_surface AS lc_experiment_query_surface,
  lc.experiment_precompute_table AS lc_experiment_precompute_table,
  lc.experiment_query_group_id AS lc_experiment_query_group_id,
  lc.experiment_precompute_skip_reason AS lc_experiment_precompute_skip_reason,
  lc.experiment_scan_date_from AS lc_experiment_scan_date_from,
  lc.experiment_scan_date_to AS lc_experiment_scan_date_to,
  lc.precompute_window_start AS lc_precompute_window_start,
  lc.precompute_window_end AS lc_precompute_window_end,
  lc.plan_fingerprint AS lc_plan_fingerprint,
  lc.estimated_rows AS lc_estimated_rows,
  lc.estimated_bytes AS lc_estimated_bytes,
  if(
    ql.is_initial_query AND notEmpty(ql.log_comment),
    concat(
      '{',
      arrayStringConcat(
        arrayMap(
          kv -> concat(toJSONString(kv.1), ':', kv.2),
          arrayFilter(
            kv -> ((kv.1) NOT IN ('timings', 'query')),
            JSONExtractKeysAndValuesRaw(ql.log_comment)
          )
        ),
        ','
      ),
      '}'
    ),
    ''
  ) AS log_comment
FROM system.query_log AS ql
WHERE ql.type != 'QueryStart';
CREATE MATERIALIZED VIEW posthog.property_values_mv TO posthog.property_values (team_id Int64, property_type LowCardinality(String), property_key String, property_value String, property_count UInt64, last_seen DateTime) AS SELECT
  team_id,
  property_type,
  property_key,
  property_value,
  property_count,
  coalesce(_timestamp, now()) AS last_seen
FROM posthog.kafka_property_values;
CREATE VIEW posthog.custom_metrics_backups AS WITH
  ['ClickHouseCustomMetric_BackupFailed', 'ClickHouseCustomMetric_BackupSuccess', 'ClickHouseCustomMetric_BackupCancelled', 'ClickHouseCustomMetric_BackupAttempts'] AS names,
  [toInt64(countIf(status = 'BACKUP_FAILED')), toInt64(countIf(status = 'BACKUP_CREATED')), toInt64(countIf(status = 'BACKUP_CANCELLED')), toInt64(countIf(status = 'CREATING_BACKUP'))] AS `values`,
  ['Number of failed backups', 'Number of successful backups', 'Number of cancelled backups', 'Number of backup attempts'] AS descriptions,
  ['gauge', 'gauge', 'gauge', 'gauge'] AS types,
  arrayJoin(arrayZip(names, `values`, descriptions, types)) AS tpl
SELECT
  tpl.1 AS name,
  map('instance', hostname()) AS labels,
  tpl.2 AS value,
  tpl.3 AS help,
  tpl.4 AS type
FROM system.backup_log
WHERE event_date = today()
GROUP BY
  event_date;
CREATE VIEW posthog.custom_metrics_dictionaries AS SELECT
  'ClickHouseCustomMetric_DictionariesFailed' AS name,
  map(
    'instance',
    hostname(),
    'database',
    d.database,
    'dictionary',
    d.dict_name,
    'uuid',
    toString(d.uuid),
    'status',
    toString(d.status)
  ) AS labels,
  toUInt64(1) AS value,
  'Dictionary is in FAILED or FAILED_AND_RELOADING status' AS help,
  'gauge' AS type
FROM
  (
    SELECT name AS dict_name, database, uuid, status
    FROM system.dictionaries
    WHERE status IN ('FAILED', 'FAILED_AND_RELOADING')
  ) AS d;
CREATE VIEW posthog.custom_metrics_part_counts AS SELECT
  'ClickHouseCustomMetric_MaxPartCountPerPartition' AS name,
  map('instance', hostname(), 'database', database, 'table', `table`, 'partition', partition) AS labels,
  part_count AS value,
  'Maximum number of active parts for any partition in a PostHog table' AS help,
  'gauge' AS type
FROM
  (
    SELECT database, `table`, partition, count() AS part_count
    FROM system.parts
    WHERE
      active
    AND
      (database = 'posthog')
    GROUP BY
      database, `table`, partition
    ORDER BY database ASC, `table` ASC, part_count DESC, partition ASC
    LIMIT 1 BY database, `table`
  );
CREATE VIEW posthog.custom_metrics_replication_queue AS WITH
  ['ClickHouseCustomMetric_ReplicationQueueStuckEntries', 'ClickHouseCustomMetric_ReplicationQueueMaxPostponedEntrySeconds', 'ClickHouseCustomMetric_ReplicationQueueMaxErrorEntrySeconds'] AS names,
  [toInt64(countIf(create_time < (now() - toIntervalDay(15)))), maxIf(dateDiff('seconds', create_time, last_postpone_time), last_postpone_time != '1970-01-01'), maxIf(dateDiff('seconds', create_time, last_exception_time), (last_exception_time != '1970-01-01') AND (last_exception_time > (now() - toIntervalMinute(5))))] AS `values`,
  ['Number of entries that have been in the replication queue for more than 15 days', 'Maximum number of seconds that an entry has been postponed', 'Maximum number of seconds that an entry has been in error'] AS descriptions,
  ['gauge', 'gauge', 'gauge'] AS types,
  arrayJoin(arrayZip(names, `values`, descriptions, types)) AS tpl
SELECT
  tpl.1 AS name,
  map('table', `table`, 'instance', hostname()) AS labels,
  tpl.2 AS value,
  tpl.3 AS help,
  tpl.4 AS type
FROM system.replication_queue
GROUP BY
  `table`
HAVING
  value > 0;
CREATE VIEW posthog.custom_metrics_server_crash AS SELECT
  'ClickHouseCustomMetric_ServerCrash' AS name,
  map('instance', hostname()) AS labels,
  count() AS value,
  'Number of server crashes for current date' AS help,
  'gauge' AS type
FROM system.crash_log
WHERE event_date = today()
GROUP BY
  hostname();
CREATE VIEW posthog.custom_metrics_table_sizes AS SELECT
  'ClickHouseCustomMetric_TableTotalBytes' AS name,
  map('instance', hostname(), 'database', database, 'table', `table`) AS labels,
  CAST(total_bytes, 'Float64') AS value,
  'Size of a database table on a given node (need a sum for sharded)' AS help,
  'gauge' AS type
FROM system.tables
WHERE
  (database NOT IN ('INFORMATION_SCHEMA', 'information_schema'))
AND
  (total_bytes IS NOT NULL);
CREATE VIEW posthog.custom_metrics_test AS SELECT
  'ClickHouseCustomMetric_Test' AS name,
  map('instance', hostname()) AS labels,
  1 AS value,
  'Test to check that the metric endpoint is working' AS help,
  'gauge' AS type;
CREATE OR REPLACE DICTIONARY posthog.web_bot_definition_dict (`regexp` String, `name` String, `category` String, `traffic_type` String, `operator` String) PRIMARY KEY regexp SOURCE(CLICKHOUSE(USER 'default' DB 'posthog' TABLE 'web_bot_definition')) LAYOUT(REGEXP_TREE()) LIFETIME(MIN 3000 MAX 3600);
CREATE TABLE posthog.conversion_goal_attributed_preaggregated (
  team_id Int64,
  job_id UUID,
  person_id UUID,
  conversion_timestamp DateTime64(6, 'UTC'),
  conversion_value Float64,
  touchpoint_timestamp DateTime64(6, 'UTC'),
  touchpoint_weight Float64,
  campaign_name String,
  source_name String,
  medium_name String,
  content_name String,
  term_name String,
  referring_domain_name String,
  gclid_name String,
  fbclid_name String,
  gad_source_name String,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at Date DEFAULT today() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_conversion_goal_attributed_preaggregated', cityHash64(person_id));
CREATE TABLE posthog.email_status (
  team_id Int64,
  message_id UUID,
  status LowCardinality(String),
  version UInt64,
  created_at DateTime64(6, 'UTC'),
  status_at DateTime64(6, 'UTC'),
  reason String,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('aux', 'posthog', 'email_status_data');
CREATE TABLE posthog.email_status_events (
  team_id Int64,
  message_id UUID,
  status LowCardinality(String),
  version UInt64,
  created_at DateTime64(6, 'UTC'),
  status_at DateTime64(6, 'UTC'),
  reason String,
  recipient String,
  function_id String,
  sending_domain LowCardinality(String),
  scheduled_at Nullable(DateTime64(6, 'UTC')),
  provider_message_id String,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('aux', 'posthog', 'email_status_events_data');
CREATE TABLE posthog.error_tracking_fingerprint_issue_state (
  team_id Int64,
  fingerprint String,
  issue_id UUID,
  issue_name Nullable(String),
  issue_description Nullable(String),
  issue_status String,
  issue_severity Nullable(String),
  assigned_user_id Nullable(Int64),
  assigned_role_id Nullable(UUID),
  first_seen DateTime64(3, 'UTC'),
  is_deleted Int8,
  version Int64,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('aux', 'posthog', 'raw_error_tracking_fingerprint_issue_state');
CREATE TABLE posthog.error_tracking_issue_tags (
  team_id Int64,
  issue_id UUID,
  key String,
  value Nullable(Int8),
  is_deleted Int8,
  version Int64,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('aux', 'posthog', 'raw_error_tracking_issue_tags');
CREATE TABLE posthog.experiment_metric_events_preaggregated (
  team_id Int64,
  job_id UUID,
  entity_id String,
  distinct_id String,
  person_id UUID DEFAULT toUUIDOrZero(entity_id),
  timestamp DateTime64(6, 'UTC'),
  event_uuid UUID,
  session_id String,
  numeric_value Float64 DEFAULT 0,
  steps Array(UInt8) DEFAULT [],
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at Date DEFAULT today() + toIntervalDay(7),
  uuid UUID ALIAS event_uuid,
  inserted_at Nullable(DateTime64(6, 'UTC')) ALIAS NULL
) ENGINE = Distributed('aux', 'posthog', 'sharded_experiment_metric_events_preaggregated', cityHash64(entity_id));
CREATE TABLE posthog.hog_invocation_results (
  team_id Int64,
  function_kind LowCardinality(String),
  function_id String,
  invocation_id String,
  parent_run_id String,
  status LowCardinality(String),
  attempts UInt8,
  is_retry UInt8,
  scheduled_at DateTime64(6, 'UTC'),
  first_scheduled_at DateTime64(6, 'UTC'),
  started_at Nullable(DateTime64(6, 'UTC')),
  finished_at Nullable(DateTime64(6, 'UTC')),
  duration_ms Nullable(UInt32),
  error_kind LowCardinality(String),
  error_message String,
  event_uuid String,
  distinct_id String,
  person_id String,
  invocation_globals String,
  version UInt64,
  is_deleted UInt8,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('aux', 'posthog', 'hog_invocation_results_data');
CREATE TABLE posthog.ingestion_warnings_main (
  team_id Int64,
  source LowCardinality(String),
  type String,
  details String CODEC(ZSTD(3)),
  timestamp DateTime64(6, 'UTC'),
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('posthog', 'posthog', 'sharded_ingestion_warnings', rand());
CREATE TABLE posthog.log_entries (
  team_id UInt64,
  log_source LowCardinality(String),
  log_source_id String,
  instance_id String,
  timestamp DateTime64(6, 'UTC'),
  level LowCardinality(String),
  message String,
  _timestamp DateTime,
  _offset UInt64
) ENGINE = Distributed('aux', 'posthog', 'log_entries_data');
CREATE TABLE posthog.marketing_conversions_preaggregated (
  team_id Int64,
  job_id UUID,
  person_id UUID,
  conversion_timestamp DateTime64(6, 'UTC'),
  conversion_math_value Float64,
  session_id String,
  campaign_name String,
  source_name String,
  medium_name String,
  content_name String,
  term_name String,
  referring_domain_name String,
  gclid_name String,
  fbclid_name String,
  gad_source_name String,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at Date DEFAULT today() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_marketing_conversions_preaggregated', cityHash64(person_id));
CREATE TABLE posthog.marketing_costs_preaggregated (
  team_id Int64,
  job_id UUID,
  source_id String,
  source_name String,
  grain LowCardinality(String),
  match_key String,
  campaign_id String,
  campaign_name String,
  ad_group_id String,
  ad_group_name String,
  ad_id String,
  ad_name String,
  cost_date Date,
  cost Float64,
  clicks Float64,
  impressions Float64,
  reported_conversions Float64,
  reported_conversion_value Float64,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at Date DEFAULT today() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_marketing_costs_preaggregated', cityHash64(source_name, campaign_id));
CREATE TABLE posthog.marketing_touchpoints_preaggregated (
  team_id Int64,
  job_id UUID,
  person_id UUID,
  touchpoint_timestamp DateTime64(6, 'UTC'),
  campaign_name String,
  source_name String,
  medium_name String,
  content_name String,
  term_name String,
  referring_domain_name String,
  gclid_name String,
  fbclid_name String,
  gad_source_name String,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at Date DEFAULT today() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_marketing_touchpoints_preaggregated', cityHash64(person_id));
CREATE TABLE posthog.message_assets (
  team_id Int64,
  function_kind LowCardinality(String),
  function_id String,
  parent_run_id String,
  invocation_id String,
  action_id String,
  kind LowCardinality(String),
  distinct_id String,
  person_id String,
  recipient String,
  subject String,
  status LowCardinality(String),
  sent_at DateTime64(6, 'UTC'),
  version UInt64,
  is_deleted UInt8,
  html String,
  _timestamp DateTime,
  _offset UInt64,
  _partition UInt64
) ENGINE = Distributed('aux', 'posthog', 'message_assets_data');
CREATE TABLE posthog.platform_alert_events (
  team_id Int64,
  configuration_id UUID,
  alert_id UUID,
  grouping_key String,
  evaluation_key String,
  kind LowCardinality(String),
  alert_name String,
  previous_state LowCardinality(String),
  state LowCardinality(String),
  episode_started_at Nullable(DateTime64(6, 'UTC')),
  value Nullable(Float64),
  labels Map(String, String),
  condition_snapshot String,
  source_config_snapshot String,
  source_detail String,
  query_duration_ms Nullable(UInt32),
  error_message String,
  consecutive_failures UInt32,
  muted_notification LowCardinality(String),
  occurred_at DateTime64(6, 'UTC'),
  source_kind LowCardinality(String),
  expires_at Date DEFAULT today() + toIntervalDay(90)
) ENGINE = Distributed('aux', 'posthog', 'sharded_platform_alert_events', cityHash64(team_id));
CREATE TABLE posthog.series_values_preaggregated (
  team_id Int64,
  job_id UUID,
  time_window_start DateTime64(6, 'UTC'),
  time_window_end DateTime64(6, 'UTC'),
  series_key String,
  value Float64,
  computed_at DateTime64(6, 'UTC') DEFAULT now(),
  expires_at DateTime64(6, 'UTC') DEFAULT now() + toIntervalDay(7)
) ENGINE = Distributed('aux', 'posthog', 'sharded_series_values_preaggregated', sipHash64(job_id));
CREATE VIEW posthog.custom_metrics AS SELECT * REPLACE(toFloat64(value) AS value)
FROM posthog.custom_metrics_test
UNION ALL
SELECT * REPLACE(toFloat64(value) AS value)
FROM posthog.custom_metrics_replication_queue
UNION ALL
SELECT * REPLACE(toFloat64(value) AS value)
FROM posthog.custom_metrics_server_crash
UNION ALL
SELECT *
FROM posthog.custom_metrics_table_sizes
UNION ALL
SELECT * REPLACE(toFloat64(value) AS value)
FROM posthog.custom_metrics_part_counts
UNION ALL
SELECT * REPLACE(toFloat64(value) AS value)
FROM posthog.custom_metrics_dictionaries
UNION ALL
SELECT
  'ClickHouseCustomMetric_S3DiskBytesUsed' AS name,
  map('instance', hostname(), 'disk', disk_name) AS labels,
  toFloat64(sum(bytes_on_disk)) AS value,
  'Bytes currently used by ClickHouse parts on S3-backed disks on this node' AS help,
  'gauge' AS type
FROM system.parts
WHERE disk_name IN ('s3disk', 'cache')
GROUP BY
  disk_name
UNION ALL
SELECT
  'ClickHouseCustomMetric_MergeFailures15m' AS name,
  map('instance', hostname()) AS labels,
  toFloat64(count()) AS value,
  'Number of failed merge operations in the last 15 minutes' AS help,
  'gauge' AS type
FROM system.part_log
WHERE
  (event_time >= (now() - toIntervalMinute(15)))
AND
  (event_type = 'MergeParts')
AND
  (error > 0)
AND
  (merge_reason != 'NotAMerge')
AND
  (error != 40)
UNION ALL
SELECT
  'ClickHouseCustomMetric_MergeRetriesMaxPerTable15m' AS name,
  map('instance', hostname()) AS labels,
  toFloat64(max(cnt)) AS value,
  'Max failed merge retries for any single table in the last 15 minutes' AS help,
  'gauge' AS type
FROM
  (
    SELECT count() AS cnt
    FROM system.part_log
    WHERE
      (event_time >= (now() - toIntervalMinute(15)))
    AND
      (event_type = 'MergeParts')
    AND
      (error > 0)
    AND
      (merge_reason != 'NotAMerge')
    AND
      (error != 40)
    GROUP BY
      database, `table`, partition_id
  );
