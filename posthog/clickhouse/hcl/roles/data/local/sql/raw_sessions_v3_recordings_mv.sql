WITH
  CAST(fromUnixTimestamp64Milli(9223372036854775), 'DateTime64(6)') AS max_ts_64,
  CAST(fromUnixTimestamp64Milli(-9223372036854775), 'DateTime64(6)') AS min_ts_64,
  toDateTime64('2299-12-31 23:59:59', 6, 'UTC') AS no_event_min_timestamp,
  toDateTime64('1900-01-01 00:00:00', 6, 'UTC') AS no_event_max_timestamp,
  CAST(NULL, 'Nullable(String)') AS null_s,
  CAST(NULL, 'Nullable(Int64)') AS null_i64,
  CAST(NULL, 'Nullable(UUID)') AS null_uuid
SELECT
  team_id,
  toUInt128(accurateCast(session_id, 'UUID')) AS session_id_v7,
  fromUnixTimestamp64Milli(toUInt64(bitShiftRight(session_id_v7, 80))) AS session_timestamp,
  initializeAggregation('argMaxState', source_table.distinct_id, min_ts_64) AS distinct_id,
  initializeAggregation('groupUniqArrayState', source_table.distinct_id) AS distinct_ids,
  no_event_min_timestamp AS min_timestamp,
  no_event_max_timestamp AS max_timestamp,
  fromUnixTimestamp(0) AS max_inserted_at,
  CAST([], 'Array(String)') AS urls,
  initializeAggregation('argMinState', null_s, max_ts_64) AS entry_url,
  initializeAggregation('argMaxState', null_s, min_ts_64) AS end_url,
  initializeAggregation('argMaxState', null_s, min_ts_64) AS last_external_click_url,
  initializeAggregation('argMinState', null_s, max_ts_64) AS browser,
  initializeAggregation('argMinState', null_s, max_ts_64) AS browser_version,
  initializeAggregation('argMinState', null_s, max_ts_64) AS os,
  initializeAggregation('argMinState', null_s, max_ts_64) AS os_version,
  initializeAggregation('argMinState', null_s, max_ts_64) AS device_type,
  initializeAggregation('argMinState', null_i64, max_ts_64) AS viewport_width,
  initializeAggregation('argMinState', null_i64, max_ts_64) AS viewport_height,
  initializeAggregation('argMinState', null_s, max_ts_64) AS geoip_country_code,
  initializeAggregation('argMinState', null_s, max_ts_64) AS geoip_subdivision_1_code,
  initializeAggregation('argMinState', null_s, max_ts_64) AS geoip_subdivision_1_name,
  initializeAggregation('argMinState', null_s, max_ts_64) AS geoip_subdivision_city_name,
  initializeAggregation('argMinState', null_s, max_ts_64) AS geoip_time_zone,
  initializeAggregation('argMinState', null_s, max_ts_64) AS entry_referring_domain,
  initializeAggregation('argMinState', null_s, max_ts_64) AS entry_utm_source,
  initializeAggregation('argMinState', null_s, max_ts_64) AS entry_utm_campaign,
  initializeAggregation('argMinState', null_s, max_ts_64) AS entry_utm_medium,
  initializeAggregation('argMinState', null_s, max_ts_64) AS entry_utm_term,
  initializeAggregation('argMinState', null_s, max_ts_64) AS entry_utm_content,
  initializeAggregation('argMinState', null_s, max_ts_64) AS entry_gclid,
  initializeAggregation('argMinState', null_s, max_ts_64) AS entry_gad_source,
  initializeAggregation('argMinState', null_s, max_ts_64) AS entry_fbclid,
  initializeAggregation('argMinState', false, max_ts_64) AS entry_has_gclid,
  initializeAggregation('argMinState', false, max_ts_64) AS entry_has_fbclid,
  initializeAggregation('argMinState', CAST([], 'Array(String)'), max_ts_64) AS entry_ad_ids_set,
  initializeAggregation(
    'argMinState',
    tuple(null_s, null_s, null_s, null_s, false, false, null_s),
    max_ts_64
  ) AS entry_channel_type_properties,
  initializeAggregation('uniqState', null_uuid) AS pageview_uniq,
  initializeAggregation('uniqState', null_uuid) AS autocapture_uniq,
  initializeAggregation('uniqState', null_uuid) AS screen_uniq,
  initializeAggregation('uniqUpToState(1)', null_uuid) AS page_screen_uniq_up_to,
  false AS has_autocapture,
  CAST([], 'Array(String)') AS flag_key_values,
  CAST([], 'Array(String)') AS event_names,
  CAST([], 'Array(String)') AS hosts,
  CAST([], 'Array(String)') AS emails,
  true AS has_replay_events
FROM posthog.sharded_session_replay_events AS source_table
WHERE
  (bitAnd(bitShiftRight(toUInt128(accurateCastOrNull(session_id, 'UUID')), 76), 15) = 7)
AND
  ((fromUnixTimestamp64Milli(toUInt64(bitShiftRight(toUInt128(accurateCastOrNull(session_id, 'UUID')), 80))) >= (min_first_timestamp - toIntervalDay(31))) AND (fromUnixTimestamp64Milli(toUInt64(bitShiftRight(toUInt128(accurateCastOrNull(session_id, 'UUID')), 80))) <= (min_first_timestamp + toIntervalDay(31))))
AND
  true
