use std::{
    sync::Arc,
    time::{Duration, Instant},
};

use async_trait::async_trait;
use chrono::{DateTime, Utc};

use common_types::error_tracking::RawFrameId;
use moka::{
    future::{Cache, CacheBuilder},
    Expiry,
};

use sqlx::{pool::PoolConnection, Connection, PgPool, Postgres};

use crate::{
    core::config::ResolverConfig,
    core::write_attribution::{record_frame_write, FrameWriteOutcome},
    error::{JsResolveErr, ProguardError, ResolveError, UnhandledError},
    frames::{releases::ReleaseRecord, Frame, RawFrame},
    langs::native::DebugImage,
    metric_consts::{
        FRAME_CACHE_HITS, FRAME_CACHE_MISSES, FRAME_DB_HITS, FRAME_DB_MISSES, FRAME_SAVE_TIME,
        RELEASE_ID_CACHE_HITS, RELEASE_ID_CACHE_MISSES, SUSPICIOUS_FRAMES_DETECTED,
    },
    symbolication::resolve::Resolve,
    symbolication::symbol::records::{
        classify_frame_snapshot, unchanged_snapshot_needs_refresh, ErrorTrackingStackFrame,
        FrameResultTtlPolicy,
    },
    symbolication::symbol::{
        miss_breaker::{FrameLookup, FrameMissBreaker, FrameMissBreakerConfig},
        SymbolResolver,
    },
    symbolication::symbol_store::{
        chunk_id::OrChunkId,
        dart_minified_names::lookup_minified_type,
        proguard::{FetchedMapping, ProguardRef},
        saving::{truncate_ref, SymbolSetRecord},
        Catalog,
    },
    types::operator::TeamId,
};
use uuid::Uuid;

const FRAME_EXPIRY_FALLBACK_SECONDS: u64 = 300;

// `SET LOCAL` ends with the transaction, so it never reaches the next client of the pooled or
// pgbouncer connection. One simple query carries both statements in one round trip.
const BEGIN_ASYNC_COMMIT: &str = "BEGIN; SET LOCAL synchronous_commit = off";

// sqlx counts a transaction as open only after BEGIN returns, so a save dropped mid-BEGIN (the
// item deadline cancels it) queues no rollback. The pool would then hand out a connection that
// is still inside this transaction. Closing the connection unless the save finished prevents it.
struct CloseUnlessFinished(Option<PoolConnection<Postgres>>);

impl CloseUnlessFinished {
    fn conn(&mut self) -> &mut PoolConnection<Postgres> {
        self.0.as_mut().expect("connection is held until finish")
    }

    fn finish(mut self) {
        self.0.take();
    }
}

impl Drop for CloseUnlessFinished {
    fn drop(&mut self) {
        if let Some(conn) = self.0.as_mut() {
            conn.close_on_drop();
        }
    }
}

#[derive(Clone)]
pub struct LocalSymbolResolver {
    catalog: Arc<Catalog>,
    cache: Cache<RawFrameId, CachedFrames>,
    // (team_id, sorted truncated refs) -> latest release id, including None results. Without
    // this, every exception with symbol-set refs costs one Postgres query per resolve, even
    // when frame resolution itself is fully served from the frame cache above. Refs are
    // event-controlled, so the cache is byte-weighted rather than entry-counted, like the
    // negative cache in the Saving layer.
    release_id_cache: Cache<(TeamId, Vec<String>), Option<Uuid>>,
    pool: PgPool,
    base_ttl_policy: FrameResultTtlPolicy,
    // Lines of pre/post source context to attach per resolved frame.
    context_lines: usize,
    skip_unchanged_rewrites: bool,
    frame_save_async_commit: bool,
    miss_breaker: FrameMissBreaker,
}

// Each entry carries the per-frame policy that judged its Postgres freshness, so the
// in-memory expiry and the stored-row freshness check cannot disagree.
#[derive(Clone)]
struct CachedFrames {
    records: Vec<ErrorTrackingStackFrame>,
    ttl_policy: FrameResultTtlPolicy,
}

struct FrameCacheExpiry;

impl Expiry<RawFrameId, CachedFrames> for FrameCacheExpiry {
    fn expire_after_create(
        &self,
        key: &RawFrameId,
        value: &CachedFrames,
        _created_at: Instant,
    ) -> Option<Duration> {
        Some(expiration_duration(key, value))
    }

    fn expire_after_update(
        &self,
        key: &RawFrameId,
        value: &CachedFrames,
        _updated_at: Instant,
        _duration_until_expiry: Option<Duration>,
    ) -> Option<Duration> {
        Some(expiration_duration(key, value))
    }
}

fn expiration_duration(key: &RawFrameId, value: &CachedFrames) -> Duration {
    value
        .ttl_policy
        .ttl_for_records(key, &value.records)
        .to_std()
        .unwrap_or_else(|err| {
            tracing::warn!(error = %err, "invalid frame cache ttl, using fallback");
            Duration::from_secs(FRAME_EXPIRY_FALLBACK_SECONDS)
        })
}

impl LocalSymbolResolver {
    pub fn new(config: &ResolverConfig, catalog: Arc<Catalog>, pool: PgPool) -> Self {
        let base_ttl_policy = FrameResultTtlPolicy::new(
            chrono::Duration::seconds(config.frame_resolved_ttl_seconds as i64),
            chrono::Duration::seconds(config.frame_unresolved_ttl_seconds as i64),
        );
        let cache = CacheBuilder::new(config.frame_cache_size)
            .expire_after(FrameCacheExpiry)
            .build();

        let release_id_cache = CacheBuilder::new(config.release_id_cache_max_bytes)
            .weigher(|(_, refs): &(TeamId, Vec<String>), _: &Option<Uuid>| {
                // Bound by the bytes actually held; saturate rather than wrap for huge keys.
                refs.iter()
                    .map(String::len)
                    .sum::<usize>()
                    .try_into()
                    .unwrap_or(u32::MAX)
            })
            .time_to_live(Duration::from_secs(config.release_id_cache_ttl_seconds))
            .build();

        Self {
            catalog,
            pool,
            cache,
            release_id_cache,
            base_ttl_policy,
            context_lines: config.context_line_count,
            skip_unchanged_rewrites: config.skip_unchanged_frame_rewrites,
            frame_save_async_commit: config.frame_save_async_commit,
            miss_breaker: FrameMissBreaker::new(FrameMissBreakerConfig {
                mode: config.frame_miss_breaker_mode,
                window: Duration::from_secs(config.frame_miss_breaker_window_seconds),
                min_lookups: config.frame_miss_breaker_min_lookups,
                miss_ratio: config.frame_miss_breaker_miss_ratio,
                cooldown: Duration::from_secs(config.frame_miss_breaker_cooldown_seconds),
                probe_lookups: config.frame_miss_breaker_probe_lookups,
            }),
        }
    }

    pub async fn resolve(
        &self,
        team_id: i32,
        frame: &RawFrame,
        debug_images: &[DebugImage],
    ) -> Result<Vec<Frame>, UnhandledError> {
        if frame.is_suspicious() {
            metrics::counter!(SUSPICIOUS_FRAMES_DETECTED, "frame_type" => "raw").increment(1);
        }
        let raw_id = frame.raw_id(team_id, debug_images);
        let ttl_policy = self.base_ttl_policy.for_frame(frame);
        let mut cache_miss = false;
        let cached = self
            .cache
            .try_get_with(raw_id.clone(), async {
                cache_miss = true;
                let records = if self.miss_breaker.admits(team_id, Instant::now()) {
                    self.resolve_impl(frame, raw_id.clone(), debug_images, ttl_policy)
                        .await?
                } else {
                    self.resolve_unsaved(frame, &raw_id, debug_images).await?
                };
                Ok::<_, UnhandledError>(CachedFrames {
                    records,
                    ttl_policy,
                })
            })
            .await
            .map_err(|e| UnhandledError::Other(e.to_string()))?;

        if cache_miss {
            metrics::counter!(FRAME_CACHE_MISSES).increment(1);
        } else {
            metrics::counter!(FRAME_CACHE_HITS).increment(1);
        }

        let mut frames: Vec<Frame> = cached.records.into_iter().map(|f| f.contents).collect();
        // Cached frames are shared between events, so the variables come from this event's frame.
        if let RawFrame::Php(php) = frame {
            for resolved in frames.iter_mut() {
                resolved.code_variables = php.code_variables.clone();
            }
        }
        Ok(frames)
    }

    async fn resolve_impl(
        &self,
        frame: &RawFrame,
        raw_id: RawFrameId,
        debug_images: &[DebugImage],
        ttl_policy: FrameResultTtlPolicy,
    ) -> Result<Vec<ErrorTrackingStackFrame>, UnhandledError> {
        let stored =
            match ErrorTrackingStackFrame::load_snapshot(&self.pool, &raw_id, ttl_policy).await {
                Ok(stored) => stored,
                Err(error) => {
                    self.miss_breaker
                        .record(raw_id.team_id, FrameLookup::Miss, Instant::now());
                    return Err(error);
                }
            };
        if stored.fresh {
            self.miss_breaker
                .record(raw_id.team_id, FrameLookup::Fresh, Instant::now());
            metrics::counter!(FRAME_DB_HITS).increment(1);
            return Ok(stored.records);
        }

        metrics::counter!(FRAME_DB_MISSES).increment(1);

        if stored.records.is_empty() {
            self.miss_breaker
                .record(raw_id.team_id, FrameLookup::Miss, Instant::now());
            return self
                .resolve_and_save(frame, &raw_id, debug_images, ttl_policy, &stored.records)
                .await;
        }

        // Any stored part means the frame is known, so a half-written snapshot is stale. A stale
        // frame whose resolve or save fails is a miss, because nothing refreshes or caches it.
        let result = self
            .resolve_and_save(frame, &raw_id, debug_images, ttl_policy, &stored.records)
            .await;
        let lookup = if result.is_ok() {
            FrameLookup::Stale
        } else {
            FrameLookup::Miss
        };
        self.miss_breaker
            .record(raw_id.team_id, lookup, Instant::now());
        result
    }

    async fn resolve_and_save(
        &self,
        frame: &RawFrame,
        raw_id: &RawFrameId,
        debug_images: &[DebugImage],
        ttl_policy: FrameResultTtlPolicy,
        stored: &[ErrorTrackingStackFrame],
    ) -> Result<Vec<ErrorTrackingStackFrame>, UnhandledError> {
        let resolved = frame
            .resolve(
                raw_id.team_id,
                &self.catalog,
                debug_images,
                self.context_lines,
            )
            .await?;

        assert!(!resolved.is_empty()); // If this ever happens, we've got a data-dropping bug, and want to crash

        let set = if let Some(set_ref) = frame.symbol_set_ref(debug_images) {
            let mut set = SymbolSetRecord::load(&self.pool, raw_id.team_id, &set_ref).await?;
            if let Some(s) = &mut set {
                s.set_last_used(&self.pool).await?;
            }
            set
        } else {
            None
        };

        let records = frame_records(&resolved, set.as_ref().map(|s| s.id));

        let write_outcome = classify_frame_snapshot(stored, &records);
        let persisted = self.skip_unchanged_rewrites
            && write_outcome == FrameWriteOutcome::Unchanged
            && self
                .persist_unchanged_snapshot(raw_id, stored, records.len() as u64, ttl_policy)
                .await?;

        if !persisted {
            let refresh_if_older_than = self
                .skip_unchanged_rewrites
                .then(|| Utc::now() - ttl_policy.refresh_age(raw_id, stored));
            self.save_records(&records, write_outcome, refresh_if_older_than)
                .await?;
        }

        count_suspicious(&records);
        Ok(records)
    }

    // Skips the stored frame read, the symbol set lookup and the save. The UI then shows
    // these frames without source context.
    async fn resolve_unsaved(
        &self,
        frame: &RawFrame,
        raw_id: &RawFrameId,
        debug_images: &[DebugImage],
    ) -> Result<Vec<ErrorTrackingStackFrame>, UnhandledError> {
        let resolved = frame
            .resolve(
                raw_id.team_id,
                &self.catalog,
                debug_images,
                self.context_lines,
            )
            .await?;
        assert!(!resolved.is_empty());

        let records = frame_records(&resolved, None);
        count_suspicious(&records);
        Ok(records)
    }

    async fn save_records(
        &self,
        records: &[ErrorTrackingStackFrame],
        write_outcome: FrameWriteOutcome,
        refresh_if_older_than: Option<DateTime<Utc>>,
    ) -> Result<(), UnhandledError> {
        if !self.frame_save_async_commit {
            let _save_time = common_metrics::timing_guard_high_precision(FRAME_SAVE_TIME, &[])
                .label("commit", "sync");
            for record in records {
                let rows_affected = match record
                    .save_with_refresh_guard(&self.pool, refresh_if_older_than)
                    .await
                {
                    Ok(rows_affected) => rows_affected,
                    Err(error) => {
                        record_frame_write(FrameWriteOutcome::Error, 0);
                        return Err(error);
                    }
                };
                record_frame_write(write_outcome, rows_affected);
            }
            return Ok(());
        }

        let _save_time = common_metrics::timing_guard_high_precision(FRAME_SAVE_TIME, &[])
            .label("commit", "async");
        match self
            .save_records_async_commit(records, refresh_if_older_than)
            .await
        {
            Ok(rows_affected) => {
                for rows in rows_affected {
                    record_frame_write(write_outcome, rows);
                }
                Ok(())
            }
            Err(error) => {
                record_frame_write(FrameWriteOutcome::Error, 0);
                Err(error)
            }
        }
    }

    async fn save_records_async_commit(
        &self,
        records: &[ErrorTrackingStackFrame],
        refresh_if_older_than: Option<DateTime<Utc>>,
    ) -> Result<Vec<u64>, UnhandledError> {
        let mut conn = CloseUnlessFinished(Some(self.pool.acquire().await?));
        let mut txn = conn.conn().begin_with(BEGIN_ASYNC_COMMIT).await?;
        let mut rows_affected = Vec::with_capacity(records.len());
        for record in records {
            rows_affected.push(
                record
                    .save_with_refresh_guard(&mut *txn, refresh_if_older_than)
                    .await?,
            );
        }
        txn.commit().await?;
        conn.finish();
        Ok(rows_affected)
    }

    // Persists an unchanged snapshot without rewriting the rows: skips outright while
    // every stored row is still well inside its TTL, and otherwise refreshes
    // created_at alone. Returns false when the refresh touched fewer rows than the
    // snapshot holds (a concurrent delete, such as symbol-set cleanup), so the caller
    // falls back to the full upsert and restores the rows. Any error also fails open
    // through the caller's normal save path semantics.
    async fn persist_unchanged_snapshot(
        &self,
        raw_id: &RawFrameId,
        stored: &[ErrorTrackingStackFrame],
        part_count: u64,
        ttl_policy: FrameResultTtlPolicy,
    ) -> Result<bool, UnhandledError> {
        // A racing writer can leave a multi-part snapshot half written. A timestamp-only refresh
        // spanning every part would mark that mixed snapshot fresh for a full
        // TTL. A single-part save is atomic, so only single-part snapshots take
        // the timestamp-only path.
        if part_count != 1 {
            return Ok(false);
        }

        let now = Utc::now();
        if !unchanged_snapshot_needs_refresh(&ttl_policy, raw_id, stored, now) {
            record_frame_write(FrameWriteOutcome::Skipped, 0);
            return Ok(true);
        }

        let rows_affected =
            match ErrorTrackingStackFrame::refresh_created_at(&self.pool, raw_id, now).await {
                Ok(rows_affected) => rows_affected,
                Err(error) => {
                    record_frame_write(FrameWriteOutcome::Error, 0);
                    return Err(error);
                }
            };
        if rows_affected < part_count {
            return Ok(false);
        }

        record_frame_write(FrameWriteOutcome::Refreshed, rows_affected);
        Ok(true)
    }
}

fn frame_records(resolved: &[Frame], symbol_set_id: Option<Uuid>) -> Vec<ErrorTrackingStackFrame> {
    resolved
        .iter()
        .map(|r_frame| {
            ErrorTrackingStackFrame::new(
                r_frame.frame_id.clone(),
                symbol_set_id,
                r_frame.clone(),
                r_frame.resolved,
                r_frame.context.clone(),
            )
        })
        .collect()
}

fn count_suspicious(records: &[ErrorTrackingStackFrame]) {
    for record in records {
        if record.contents.suspicious {
            metrics::counter!(SUSPICIOUS_FRAMES_DETECTED, "frame_type" => "resolved").increment(1);
        }
    }
}

#[async_trait]
impl SymbolResolver for LocalSymbolResolver {
    async fn resolve_raw_frame(
        &self,
        team_id: TeamId,
        frame: &RawFrame,
        debug_images: &[DebugImage],
    ) -> Result<Vec<Frame>, UnhandledError> {
        self.resolve(team_id, frame, debug_images).await
    }

    async fn resolve_java_class(
        &self,
        team_id: TeamId,
        symbolset_ref: OrChunkId<ProguardRef>,
        class: String,
    ) -> Result<String, ResolveError> {
        let map: Arc<FetchedMapping> = self.catalog.pg.lookup(team_id, symbolset_ref).await?;
        let result = map
            .remap_class(class.as_str())?
            .ok_or(ProguardError::MissingClass)?;
        Ok(result)
    }

    async fn resolve_dart_minified_name(
        &self,
        team_id: TeamId,
        chunk_id: String,
        minified_name: &str,
    ) -> Result<String, ResolveError> {
        // TODO - implement this properly once we have a real Dart minification resolver
        let sourcemap = self
            .catalog
            .smp
            .lookup(team_id, OrChunkId::ChunkId(chunk_id))
            .await?;

        let minified_names = sourcemap
            .get_dart_minified_names()
            .ok_or(ResolveError::from(JsResolveErr::InvalidSourceAndMap))?;

        lookup_minified_type(minified_names, minified_name)
            .ok_or(ResolveError::from(JsResolveErr::InvalidSourceAndMap))
    }

    async fn latest_release_id(
        &self,
        team_id: TeamId,
        symbol_set_refs: &[String],
    ) -> Result<Option<Uuid>, UnhandledError> {
        if symbol_set_refs.is_empty() {
            return Ok(None);
        }

        // Truncated to the ref size the DB matches on, which caps what an event-controlled
        // ref can pin in the cache key. Sorted so frame-order variations of the same stack
        // share a cache entry, and deduped because truncation can collapse distinct refs.
        let mut refs: Vec<String> = symbol_set_refs
            .iter()
            .map(|r| truncate_ref(r).to_string())
            .collect();
        refs.sort_unstable();
        refs.dedup();

        let mut cache_miss = false;
        let release_id = self
            .release_id_cache
            .try_get_with((team_id, refs.clone()), async {
                cache_miss = true;
                ReleaseRecord::latest_id_for_symbol_set_refs(&self.pool, &refs, team_id).await
            })
            .await
            .map_err(|e| UnhandledError::Other(e.to_string()))?;

        if cache_miss {
            metrics::counter!(RELEASE_ID_CACHE_MISSES).increment(1);
        } else {
            metrics::counter!(RELEASE_ID_CACHE_HITS).increment(1);
        }

        Ok(release_id)
    }
}

#[cfg(test)]
mod test {

    use std::sync::Arc;

    use bytes::Bytes;
    use common_types::ClickHouseEvent;
    use httpmock::MockServer;
    use mockall::predicate;
    use posthog_symbol_data::{write_symbol_data, SourceAndMap};
    use sqlx::{
        postgres::{PgConnectOptions, PgPoolOptions},
        PgPool,
    };
    use symbolic::sourcemapcache::SourceMapCacheWriter;
    use uuid::Uuid;

    use super::{CloseUnlessFinished, BEGIN_ASYNC_COMMIT};
    use crate::{
        core::config::ResolverConfig,
        core::types::Stacktrace,
        frames::RawFrame,
        langs::{hermes::RawHermesFrame, CommonFrameMetadata},
        symbolication::symbol::records::ErrorTrackingStackFrame,
        symbolication::symbol::{
            local::LocalSymbolResolver, miss_breaker::FrameMissBreakerMode, SymbolResolver,
        },
        symbolication::symbol_store::{
            apple::AppleProvider,
            chunk_id::ChunkIdFetcher,
            hermesmap::HermesMapProvider,
            native::NativeProvider,
            proguard::ProguardProvider,
            saving::{truncate_ref, Saving, SymbolSetRecord, MAX_REF_BYTES},
            sourcemap::SourcemapProvider,
            Catalog, MockS3Client,
        },
        types::RawExceptionProperties,
    };

    const CHUNK_PATH: &str = "/static/chunk-PGUQKT6S.js";
    const MINIFIED: &[u8] = include_bytes!("../../../../tests/static/chunk-PGUQKT6S.js");
    const MAP: &[u8] = include_bytes!("../../../../tests/static/chunk-PGUQKT6S.js.map");
    const EXAMPLE_EXCEPTION: &str =
        include_str!("../../../../tests/static/raw_ch_exception_list.json");

    async fn setup_test_context<S>(
        pool: PgPool,
        s3_init: S,
    ) -> (ResolverConfig, Catalog, MockServer)
    where
        S: FnOnce(&ResolverConfig, MockS3Client) -> MockS3Client,
    {
        let mut config = ResolverConfig::init_with_defaults().unwrap();
        config.object_storage_bucket = "test-bucket".to_string();
        config.ss_prefix = "test-prefix".to_string();
        config.allow_internal_ips = true; // Gonna be hitting the sourcemap mocks

        let server = MockServer::start();
        server.mock(|when, then| {
            when.method("GET").path(CHUNK_PATH);
            then.status(200).body(MINIFIED);
        });

        server.mock(|when, then| {
            // Our minified example source uses a relative URL, formatted like this
            when.method("GET").path(format!("{CHUNK_PATH}.map"));
            then.status(200).body(MAP);
        });

        let client = MockS3Client::default();

        let client = s3_init(&config, client);

        let client = Arc::new(client);

        let chunk_id_smp = ChunkIdFetcher::new(
            SourcemapProvider::new(&config),
            client.clone(),
            pool.clone(),
            config.object_storage_bucket.clone(),
        );

        let saving_smp = Saving::new(
            chunk_id_smp,
            pool.clone(),
            client.clone(),
            config.object_storage_bucket.clone(),
            config.ss_prefix.clone(),
            std::time::Duration::from_secs(config.symbol_set_negative_cache_ttl_seconds),
        );

        let hmp = ChunkIdFetcher::new(
            HermesMapProvider::new(&config),
            client.clone(),
            pool.clone(),
            config.object_storage_bucket.clone(),
        );

        let pgp = ChunkIdFetcher::new(
            ProguardProvider::new(&config),
            client.clone(),
            pool.clone(),
            config.object_storage_bucket.clone(),
        );

        let apple = ChunkIdFetcher::new(
            AppleProvider::new(&config),
            client.clone(),
            pool.clone(),
            config.object_storage_bucket.clone(),
        );

        let native = ChunkIdFetcher::new(
            NativeProvider::new(&config),
            client.clone(),
            pool.clone(),
            config.object_storage_bucket.clone(),
        );

        let catalog = Catalog::new(saving_smp, hmp, pgp, apple, native);

        (config, catalog, server)
    }

    fn get_test_frame(server: &MockServer) -> RawFrame {
        let exception: ClickHouseEvent = serde_json::from_str(EXAMPLE_EXCEPTION).unwrap();
        let mut props: RawExceptionProperties =
            serde_json::from_str(&exception.properties.unwrap()).unwrap();
        let Stacktrace::Raw {
            frames: mut test_stack,
        } = props.exception_list.swap_remove(0).stack.unwrap()
        else {
            panic!("Expected a Raw stacktrace")
        };

        // We're going to pretend our stack consists exclusively of JS frames whose source
        // we have locally
        test_stack.retain(|s| {
            let RawFrame::JavaScriptWeb(s) = s else {
                return false;
            };
            s.source_url.as_ref().unwrap().contains(CHUNK_PATH)
        });

        for frame in test_stack.iter_mut() {
            let RawFrame::JavaScriptWeb(frame) = frame else {
                panic!("Expected a JavaScript frame")
            };
            // Our test data contains our /actual/ source urls - we need to swap that to localhost
            // When I first wrote this test, I forgot to do this, and it took me a while to figure out
            // why the test was passing before I'd even set up the mockserver - which was pretty cool, tbh
            frame.source_url = Some(server.url(CHUNK_PATH).to_string());
        }

        test_stack.pop().unwrap()
    }

    fn get_sourcemapcache_bytes() -> Vec<u8> {
        let mut result = Vec::new();
        let writer = SourceMapCacheWriter::new(
            core::str::from_utf8(MINIFIED).unwrap(),
            core::str::from_utf8(MAP).unwrap(),
        )
        .unwrap();

        writer.serialize(&mut result).unwrap();
        result
    }

    fn expect_puts_and_gets(
        config: &ResolverConfig,
        mut client: MockS3Client,
        puts: usize,
        gets: usize,
    ) -> MockS3Client {
        client
            .expect_put()
            .with(
                predicate::eq(config.object_storage_bucket.clone()),
                predicate::str::starts_with(config.ss_prefix.clone()),
                predicate::always(), // We don't assert on what we store, because who cares
            )
            .returning(|_, _, _| Ok(()))
            .times(puts);

        client
            .expect_get()
            .with(
                predicate::eq(config.object_storage_bucket.clone()),
                predicate::str::starts_with(config.ss_prefix.clone()),
            )
            .returning(|_, _| Ok(Some(Bytes::from(get_sourcemapcache_bytes()))))
            .times(gets);

        client
    }

    #[sqlx::test(migrations = "./tests/test_migrations")]
    async fn php_code_variables_come_from_the_event_being_resolved(pool: PgPool) {
        let (config, catalog, _server) = setup_test_context(pool.clone(), |_, cl| cl).await;
        let resolver = LocalSymbolResolver::new(&config, Arc::new(catalog), pool.clone());
        let resolve = |variables: Option<serde_json::Value>| {
            let mut frame = serde_json::json!({
                "platform": "php",
                "filename": "Checkout.php",
                "function": "Checkout::pay",
                "lineno": 42,
                "in_app": true,
            });
            if let Some(variables) = variables {
                frame["code_variables"] = variables;
            }
            let frame: RawFrame = serde_json::from_value(frame).unwrap();
            let resolver = &resolver;
            async move {
                let resolved = resolver.resolve_raw_frame(1, &frame, &[]).await.unwrap();
                assert_eq!(resolved.len(), 1);
                resolved[0].code_variables.clone()
            }
        };
        let first = Some(serde_json::json!({"$orderId": 1}));
        let second = Some(serde_json::json!({"$orderId": 2}));

        assert_eq!(resolve(first.clone()).await, first);
        // Served from the in-memory cache.
        assert_eq!(resolve(second.clone()).await, second);
        assert_eq!(resolve(None).await, None);

        // Served from the stored record.
        resolver.cache.invalidate_all();
        resolver.cache.run_pending_tasks().await;
        assert_eq!(resolve(second.clone()).await, second);

        let (stored, stored_with_code_variables): (i64, i64) = sqlx::query_as(
            "SELECT count(*), count(*) FILTER (WHERE contents->>'code_variables' IS NOT NULL)
             FROM posthog_errortrackingstackframe",
        )
        .fetch_one(&pool)
        .await
        .unwrap();
        assert_eq!((stored, stored_with_code_variables), (1, 0));
    }

    #[sqlx::test(migrations = "./tests/test_migrations")]
    pub async fn happy_path_test(pool: PgPool) {
        // We assert here that s3 receives 1 put and no gets, because we're only resolving
        // one frame, twice. Note that we're not using a caching symbol set provider, so if
        // the frame is resolved twice, unless the resolver is doing the right thing and fetching the stored
        // result from PG, it would have to fetch the sourcemap twice to resolve the frame
        let (config, catalog, server) =
            setup_test_context(pool.clone(), |c, cl| expect_puts_and_gets(c, cl, 1, 0)).await;
        let resolver = LocalSymbolResolver::new(&config, Arc::new(catalog), pool.clone());
        let frame = get_test_frame(&server);
        let resolved_1 = resolver.resolve_raw_frame(0, &frame, &[]).await.unwrap();

        // Check there's only 1 symbol set row, and only one frame row
        let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM posthog_errortrackingsymbolset")
            .fetch_one(&pool)
            .await
            .unwrap();
        assert_eq!(count, 1);

        let count: i64 = sqlx::query_scalar("SELECT COUNT(*) FROM posthog_errortrackingstackframe")
            .fetch_one(&pool)
            .await
            .unwrap();
        assert_eq!(count, 1);

        // get the symbol set (JS frame: debug images are irrelevant)
        let set_ref = frame.symbol_set_ref(&[]);
        let set = SymbolSetRecord::load(&pool, 0, &set_ref.unwrap())
            .await
            .unwrap()
            .unwrap();

        // get the frame
        let frame_id = frame.raw_id(0, &[]);
        let frame = ErrorTrackingStackFrame::load_all(&pool, &frame_id, resolver.base_ttl_policy)
            .await
            .unwrap()
            .pop()
            .unwrap();

        assert_eq!(frame.symbol_set_id.unwrap(), set.id);

        // Re-do the resolution, which will then hit the in-memory frame cache
        let frame = get_test_frame(&server);
        let resolved_2 = resolver.resolve_raw_frame(0, &frame, &[]).await.unwrap();

        resolver.cache.invalidate_all();
        resolver.cache.run_pending_tasks().await;
        assert_eq!(resolver.cache.entry_count(), 0);

        // Now we should hit PG for the frame
        let frame = get_test_frame(&server);
        let resolved_3 = resolver.resolve_raw_frame(0, &frame, &[]).await.unwrap();

        assert_eq!(resolved_1, resolved_2);
        assert_eq!(resolved_2, resolved_3);
    }

    // With the flag on, a re-resolution that produces an identical snapshot must keep
    // the stored row fresh (or every pod re-resolves the frame on each cache miss)
    // while keeping a single, content-identical row.
    #[sqlx::test(migrations = "./tests/test_migrations")]
    pub async fn unchanged_reresolution_keeps_row_fresh_without_reinserting(pool: PgPool) {
        // The second resolve reloads the symbol set from storage, so the mock must
        // return the persisted format (write_symbol_data), not the sourcemapcache
        // bytes expect_puts_and_gets serves.
        let stored_payload = Bytes::from(
            write_symbol_data(SourceAndMap {
                minified_source: String::from_utf8(MINIFIED.to_vec()).unwrap(),
                sourcemap: String::from_utf8(MAP.to_vec()).unwrap(),
            })
            .unwrap(),
        );
        let (mut config, catalog, server) = setup_test_context(pool.clone(), move |c, mut cl| {
            cl.expect_put()
                .with(
                    predicate::eq(c.object_storage_bucket.clone()),
                    predicate::str::starts_with(c.ss_prefix.clone()),
                    predicate::always(),
                )
                .returning(|_, _, _| Ok(()))
                .times(1);
            cl.expect_get()
                .with(
                    predicate::eq(c.object_storage_bucket.clone()),
                    predicate::str::starts_with(c.ss_prefix.clone()),
                )
                .returning(move |_, _| Ok(Some(stored_payload.clone())))
                .times(1);
            cl
        })
        .await;
        config.skip_unchanged_frame_rewrites = true;
        // A zero TTL makes the stored row stale immediately, forcing the second
        // resolve down the re-resolution path.
        config.frame_resolved_ttl_seconds = 0;
        let resolver = LocalSymbolResolver::new(&config, Arc::new(catalog), pool.clone());

        let frame = get_test_frame(&server);
        let resolved_1 = resolver.resolve_raw_frame(0, &frame, &[]).await.unwrap();

        let (id_1, created_1): (Uuid, chrono::DateTime<chrono::Utc>) =
            sqlx::query_as("SELECT id, created_at FROM posthog_errortrackingstackframe")
                .fetch_one(&pool)
                .await
                .unwrap();

        resolver.cache.invalidate_all();
        resolver.cache.run_pending_tasks().await;

        let frame = get_test_frame(&server);
        let resolved_2 = resolver.resolve_raw_frame(0, &frame, &[]).await.unwrap();
        assert_eq!(resolved_1, resolved_2);

        let rows: Vec<(Uuid, chrono::DateTime<chrono::Utc>)> =
            sqlx::query_as("SELECT id, created_at FROM posthog_errortrackingstackframe")
                .fetch_all(&pool)
                .await
                .unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].0, id_1);
        assert!(rows[0].1 > created_1);
    }

    // Records the synchronous_commit value each frame and symbol set write runs under.
    async fn record_synchronous_commit_per_write(pool: &PgPool) {
        sqlx::raw_sql(
            r#"
            CREATE TABLE synchronous_commit_seen (table_name text, setting text);
            CREATE FUNCTION record_synchronous_commit() RETURNS trigger AS $$
            BEGIN
                INSERT INTO synchronous_commit_seen
                VALUES (TG_TABLE_NAME, current_setting('synchronous_commit'));
                RETURN NEW;
            END
            $$ LANGUAGE plpgsql;
            CREATE TRIGGER record_frame_writes BEFORE INSERT OR UPDATE
                ON posthog_errortrackingstackframe
                FOR EACH ROW EXECUTE FUNCTION record_synchronous_commit();
            CREATE TRIGGER record_symbol_set_writes BEFORE INSERT OR UPDATE
                ON posthog_errortrackingsymbolset
                FOR EACH ROW EXECUTE FUNCTION record_synchronous_commit();
            "#,
        )
        .execute(pool)
        .await
        .unwrap();
    }

    #[sqlx::test(migrations = "./tests/test_migrations")]
    pub async fn frame_save_async_commit_applies_only_to_the_frame_save_transaction(
        pool_options: PgPoolOptions,
        connect_options: PgConnectOptions,
    ) {
        // One connection, so a setting that leaks past commit shows on the next query.
        let pool = pool_options
            .max_connections(1)
            .connect_with(connect_options.options([("synchronous_commit", "on")]))
            .await
            .unwrap();
        record_synchronous_commit_per_write(&pool).await;
        let (mut config, catalog, server) =
            setup_test_context(pool.clone(), |c, cl| expect_puts_and_gets(c, cl, 2, 0)).await;
        let catalog = Arc::new(catalog);
        let frame = get_test_frame(&server);

        for (team_id, async_commit, frame_write_setting) in [(1, true, "off"), (2, false, "on")] {
            config.frame_save_async_commit = async_commit;
            let resolver = LocalSymbolResolver::new(&config, catalog.clone(), pool.clone());
            resolver
                .resolve_raw_frame(team_id, &frame, &[])
                .await
                .unwrap();

            let seen: Vec<(String, String)> = sqlx::query_as(
                "SELECT DISTINCT table_name, setting FROM synchronous_commit_seen ORDER BY table_name",
            )
            .fetch_all(&pool)
            .await
            .unwrap();
            assert_eq!(
                seen,
                vec![
                    (
                        "posthog_errortrackingstackframe".to_string(),
                        frame_write_setting.to_string()
                    ),
                    (
                        "posthog_errortrackingsymbolset".to_string(),
                        "on".to_string()
                    ),
                ],
                "async_commit={async_commit}"
            );

            let session_setting: String = sqlx::query_scalar("SHOW synchronous_commit")
                .fetch_one(&pool)
                .await
                .unwrap();
            assert_eq!(session_setting, "on", "async_commit={async_commit}");

            sqlx::query("TRUNCATE synchronous_commit_seen")
                .execute(&pool)
                .await
                .unwrap();
        }
    }

    #[sqlx::test(migrations = "./tests/test_migrations")]
    pub async fn abandoned_frame_save_does_not_return_its_transaction_to_the_pool(
        pool_options: PgPoolOptions,
        connect_options: PgConnectOptions,
    ) {
        let pool = pool_options
            .max_connections(1)
            .connect_with(connect_options.options([("synchronous_commit", "on")]))
            .await
            .unwrap();
        let mut conn = CloseUnlessFinished(Some(pool.acquire().await.unwrap()));
        // The server state a save leaves when it is cancelled after BEGIN reached Postgres.
        sqlx::raw_sql(BEGIN_ASYNC_COMMIT)
            .execute(&mut **conn.conn())
            .await
            .unwrap();
        drop(conn);

        let next_user_setting: String = sqlx::query_scalar("SHOW synchronous_commit")
            .fetch_one(&pool)
            .await
            .unwrap();
        assert_eq!(next_user_setting, "on");
    }

    #[sqlx::test(migrations = "./tests/test_migrations")]
    pub async fn hermes_frame_without_chunk_id_keeps_its_failure_for_the_resolved_ttl(
        pool: PgPool,
    ) {
        let (mut config, catalog, _server) = setup_test_context(pool.clone(), |_, cl| cl).await;
        config.frame_unresolved_ttl_seconds = 0;
        let resolver = LocalSymbolResolver::new(&config, Arc::new(catalog), pool.clone());

        for (chunk_id, expect_long_ttl) in [(None, true), (Some("never-uploaded"), false)] {
            let frame = RawFrame::Hermes(RawHermesFrame {
                column: Some(1000),
                source: "index.android.bundle".to_string(),
                fn_name: "anonymous".to_string(),
                chunk_id: chunk_id.map(str::to_string),
                meta: CommonFrameMetadata::default(),
            });
            let raw_id = frame.raw_id(0, &[]);
            let created_at = || async {
                sqlx::query_scalar::<_, chrono::DateTime<chrono::Utc>>(
                    "SELECT created_at FROM posthog_errortrackingstackframe WHERE raw_id = $1",
                )
                .bind(&raw_id.hash_id)
                .fetch_one(&pool)
                .await
                .unwrap()
            };

            let resolved = resolver.resolve_raw_frame(0, &frame, &[]).await.unwrap();
            assert!(!resolved[0].resolved, "{chunk_id:?}");
            resolver.cache.run_pending_tasks().await;
            assert_eq!(
                resolver.cache.contains_key(&raw_id),
                expect_long_ttl,
                "{chunk_id:?}"
            );

            let first_write = created_at().await;
            resolver.cache.invalidate_all();
            resolver.cache.run_pending_tasks().await;
            resolver.resolve_raw_frame(0, &frame, &[]).await.unwrap();
            assert_eq!(
                created_at().await == first_write,
                expect_long_ttl,
                "{chunk_id:?}"
            );
        }
    }

    // A Hermes frame without a chunk id needs no S3 or HTTP mock.
    fn frame_without_chunk_id(column: u32) -> RawFrame {
        RawFrame::Hermes(RawHermesFrame {
            column: Some(column),
            source: "index.android.bundle".to_string(),
            fn_name: "anonymous".to_string(),
            chunk_id: None,
            meta: CommonFrameMetadata::default(),
        })
    }

    #[sqlx::test(migrations = "./tests/test_migrations")]
    pub async fn open_frame_miss_breaker_stops_saving_only_that_teams_frames(pool: PgPool) {
        let (mut config, catalog, _server) = setup_test_context(pool.clone(), |_, cl| cl).await;
        config.frame_miss_breaker_mode = FrameMissBreakerMode::Enforce;
        config.frame_miss_breaker_min_lookups = 3;
        let resolver = LocalSymbolResolver::new(&config, Arc::new(catalog), pool.clone());
        let frame = frame_without_chunk_id;
        let (flood_team, normal_team) = (1, 2);

        for column in 0..10 {
            // A repeated frame between the new ones hits the in-memory cache, which must not
            // hide the flood.
            resolver
                .resolve_raw_frame(flood_team, &frame(0), &[])
                .await
                .unwrap();
            let resolved = resolver
                .resolve_raw_frame(flood_team, &frame(column), &[])
                .await
                .unwrap();
            assert_eq!(resolved.len(), 1, "column {column}");
        }
        resolver
            .resolve_raw_frame(normal_team, &frame(0), &[])
            .await
            .unwrap();

        // The third frame opens the breaker after its own save.
        let saved: Vec<(i32, i64)> = sqlx::query_as(
            "SELECT team_id, COUNT(*) FROM posthog_errortrackingstackframe GROUP BY team_id ORDER BY team_id",
        )
        .fetch_all(&pool)
        .await
        .unwrap();
        assert_eq!(saved, vec![(flood_team, 3), (normal_team, 1)]);
    }

    #[sqlx::test(migrations = "./tests/test_migrations")]
    pub async fn stale_frame_rows_open_the_frame_miss_breaker_only_when_their_refresh_fails(
        pool: PgPool,
    ) {
        let (mut config, catalog, _server) = setup_test_context(pool.clone(), |_, cl| cl).await;
        let catalog = Arc::new(catalog);
        let (refreshing_team, failing_team) = (1, 2);
        let frames: Vec<RawFrame> = (0..10).map(frame_without_chunk_id).collect();

        config.frame_miss_breaker_mode = FrameMissBreakerMode::Off;
        let seeding = LocalSymbolResolver::new(&config, catalog.clone(), pool.clone());
        for team_id in [refreshing_team, failing_team] {
            for frame in &frames {
                seeding
                    .resolve_raw_frame(team_id, frame, &[])
                    .await
                    .unwrap();
            }
        }
        sqlx::raw_sql(
            r#"
            UPDATE posthog_errortrackingstackframe SET created_at = created_at - interval '1 day';
            CREATE FUNCTION refuse_team_2_frame_writes() RETURNS trigger AS $$
            BEGIN
                IF NEW.team_id = 2 THEN
                    RAISE EXCEPTION 'frame write refused';
                END IF;
                RETURN NEW;
            END
            $$ LANGUAGE plpgsql;
            CREATE TRIGGER refuse_team_2_frame_writes BEFORE INSERT OR UPDATE
                ON posthog_errortrackingstackframe
                FOR EACH ROW EXECUTE FUNCTION refuse_team_2_frame_writes();
            "#,
        )
        .execute(&pool)
        .await
        .unwrap();

        config.frame_miss_breaker_mode = FrameMissBreakerMode::Enforce;
        config.frame_miss_breaker_min_lookups = 3;
        let resolver = LocalSymbolResolver::new(&config, catalog, pool.clone());
        for (team_id, expect_failed, expect_refreshed) in
            [(refreshing_team, 0, 10), (failing_team, 3, 0)]
        {
            let mut failed = 0;
            for frame in &frames {
                if resolver
                    .resolve_raw_frame(team_id, frame, &[])
                    .await
                    .is_err()
                {
                    failed += 1;
                }
            }
            let refreshed: i64 = sqlx::query_scalar(
                "SELECT COUNT(*) FROM posthog_errortrackingstackframe WHERE team_id = $1 AND created_at > now() - interval '1 hour'",
            )
            .bind(team_id)
            .fetch_one(&pool)
            .await
            .unwrap();
            assert_eq!(
                (failed, refreshed),
                (expect_failed, expect_refreshed),
                "team {team_id}: (failed resolves, refreshed rows). An open breaker skips the save"
            );
        }
    }

    async fn insert_release(pool: &PgPool, team_id: i32, days_ago: i32) -> Uuid {
        let id = Uuid::new_v4();
        sqlx::query(
            "INSERT INTO posthog_errortrackingrelease (id, team_id, hash_id, created_at, version, project)
             VALUES ($1, $2, $3, NOW() - make_interval(days => $4), '1.0', 'test-project')",
        )
        .bind(id)
        .bind(team_id)
        .bind(id.to_string())
        .bind(days_ago)
        .execute(pool)
        .await
        .unwrap();
        id
    }

    async fn bind_symbol_set(pool: &PgPool, team_id: i32, set_ref: &str, release_id: Uuid) {
        sqlx::query(
            "INSERT INTO posthog_errortrackingsymbolset (id, ref, team_id, release_id)
             VALUES ($1, $2, $3, $4)",
        )
        .bind(Uuid::new_v4())
        .bind(set_ref)
        .bind(team_id)
        .bind(release_id)
        .execute(pool)
        .await
        .unwrap();
    }

    #[sqlx::test(migrations = "./tests/test_migrations")]
    pub async fn latest_release_id_is_cached_and_ref_order_insensitive(pool: PgPool) {
        let (config, catalog, _server) = setup_test_context(pool.clone(), |_, client| client).await;
        let resolver = LocalSymbolResolver::new(&config, Arc::new(catalog), pool.clone());

        let team_id = 0;
        let old_release = insert_release(&pool, team_id, 1).await;
        bind_symbol_set(&pool, team_id, "ref_a", old_release).await;

        let first = resolver
            .latest_release_id(team_id, &["ref_b".to_string(), "ref_a".to_string()])
            .await
            .unwrap();
        assert_eq!(first, Some(old_release));

        // A fresh query would now return the newer release, so getting the old id back for the
        // reordered refs proves the lookup was served from the cache under a normalized key.
        let new_release = insert_release(&pool, team_id, 0).await;
        bind_symbol_set(&pool, team_id, "ref_b", new_release).await;

        let second = resolver
            .latest_release_id(team_id, &["ref_a".to_string(), "ref_b".to_string()])
            .await
            .unwrap();
        assert_eq!(second, Some(old_release));
    }

    #[sqlx::test(migrations = "./tests/test_migrations")]
    pub async fn latest_release_id_cache_key_uses_truncated_refs(pool: PgPool) {
        let (config, catalog, _server) = setup_test_context(pool.clone(), |_, client| client).await;
        let resolver = LocalSymbolResolver::new(&config, Arc::new(catalog), pool.clone());

        let team_id = 0;
        // Two refs the DB treats as the same symbol set: identical up to the stored ref
        // size, differing only past it.
        let prefix = "a".repeat(MAX_REF_BYTES);
        let ref_one = format!("{prefix}_tail_one");
        let ref_two = format!("{prefix}_tail_two");

        let old_release = insert_release(&pool, team_id, 1).await;
        bind_symbol_set(&pool, team_id, truncate_ref(&ref_one), old_release).await;

        let first = resolver
            .latest_release_id(team_id, &[ref_one])
            .await
            .unwrap();
        assert_eq!(first, Some(old_release));

        // Rebind the set so a fresh query would return the newer release; getting the old id
        // back for a ref with a different over-length tail proves both refs normalize to the
        // same truncated cache key.
        let new_release = insert_release(&pool, team_id, 0).await;
        sqlx::query("UPDATE posthog_errortrackingsymbolset SET release_id = $1 WHERE team_id = $2")
            .bind(new_release)
            .bind(team_id)
            .execute(&pool)
            .await
            .unwrap();

        let second = resolver
            .latest_release_id(team_id, &[ref_two])
            .await
            .unwrap();
        assert_eq!(second, Some(old_release));
    }
}
