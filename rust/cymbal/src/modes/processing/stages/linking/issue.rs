use std::{
    sync::{Arc, Mutex},
    time::Instant,
};

use chrono::{DateTime, Utc};
use common_types::format::parse_datetime_assuming_utc;
use sqlx::{Acquire, PgConnection};
use tracing::debug;
use uuid::Uuid;

use crate::core::types::notification::SeveritySource;
use crate::{
    app_context::AppContext,
    error::{contain_failure, UnhandledError},
    issue_resolution::{
        infer_issue_severity, send_fingerprint_issue_state, send_issue_created_notification,
        send_issue_reopened_notification, Issue, IssueFingerprintOverride,
    },
    metric_consts::{
        ISSUE_CREATED, ISSUE_LINKER_OPERATOR, ISSUE_RECEIPT_CHECKS, ISSUE_RECEIPT_CONNECTION_WAIT,
    },
    modes::processing::rules::assignment::{try_assignment_rules, Assignment},
    modes::processing::rules::severity::try_severity_rules,
    modes::processing::{
        batch_budget::{acquire_before, record_linked_event},
        team_db_slots::{acquire_connection, ConnectionLimits},
    },
    stages::linking::LinkingStage,
    teams::TeamManager,
    types::{
        exception_event::{ExceptionEvent, Fingerprinted, Linked, PipelineItem},
        ProcessedExceptionProperties,
    },
};

#[derive(Clone)]
pub struct IssueLinker;

enum OwnLoad {
    NotRun,
    Ran,
    Resolved(Issue),
}

#[derive(Clone, Copy)]
struct LinkingOptions {
    track_receipt: bool,
    limits: ConnectionLimits,
}

impl IssueLinker {
    async fn fetch_or_create_issue(
        input: &ExceptionEvent<Fingerprinted>,
        ctx: &AppContext,
        options: LinkingOptions,
    ) -> Result<Issue, UnhandledError> {
        // Extract name and description for the issue
        let name = input
            .proposed_issue_name()
            .map(str::to_string)
            .unwrap_or_else(|| input.exception_list()[0].exception_type.clone());

        let description = input
            .proposed_issue_description()
            .map(str::to_string)
            .unwrap_or_else(|| input.exception_list()[0].exception_message.clone());

        // Debug: a bad client timestamp is SDK/user data quality, handled by falling back.
        let event_timestamp = parse_datetime_assuming_utc(input.timestamp()).unwrap_or_else(|e| {
            debug!(
                event = input.uuid().to_string(),
                "Failed to get event timestamp, using current time, error: {:?}", e
            );
            Utc::now()
        });

        // Resolve issue (create new or find existing)
        let issue = resolve_issue(ctx, name, description, event_timestamp, input, options).await?;
        Ok(issue)
    }
}

impl IssueLinker {
    pub fn name(&self) -> &'static str {
        ISSUE_LINKER_OPERATOR
    }

    pub async fn execute(
        &self,
        item: PipelineItem<Fingerprinted>,
        ctx: LinkingStage,
    ) -> Result<PipelineItem<Linked>, UnhandledError> {
        match item {
            Err(error) => Ok(Err(error)),
            Ok(input) => contain_failure(self.name(), self.link(input, ctx).await),
        }
    }

    async fn link(
        &self,
        input: ExceptionEvent<Fingerprinted>,
        ctx: LinkingStage,
    ) -> Result<ExceptionEvent<Linked>, UnhandledError> {
        let key = (input.team_id(), input.fingerprint().value().to_string());
        let track_receipt = ctx
            .app_context
            .team_manager
            .tracks_issue_receipts(&ctx.app_context.posthog_pool, input.team_id())
            .await?;
        let options = LinkingOptions {
            track_receipt,
            limits: ctx.limits,
        };

        // Wrap the (large) event in an `Arc` so the cache-loader closures capture a cheap
        // refcount bump instead of a full deep clone. The loaders only ever borrow the
        // event, and they don't run at all on the warm-cache path, so on the hot path this
        // is one `Arc` allocation and no event copies.
        let input = Arc::new(input);

        // Two-layer cache: per-batch dedup wraps the cross-request `issue_id` cache.
        // - Per-batch cache (this `try_get_with`): events with the same fingerprint in
        //   the same batch resolve the Issue exactly once. moka serializes concurrent
        //   misses for the same key inside the batch.
        // - Cross-batch `issue_id` cache (inside `resolve_via_id_cache`): keeps the
        //   `(team_id, fingerprint) -> issue_id` mapping warm across batches and
        //   skips the expensive fingerprint JOIN on warm fingerprints.
        // Status is always read fresh from PG inside the loader, so `IssueSuppression`
        // and `maybe_reopen` never see stale state.
        let input_for_load = input.clone();
        let ctx_for_load = ctx.clone();
        let mut issue: Issue = ctx
            .batch_issue_cache
            .try_get_with(key.clone(), async move {
                resolve_via_id_cache(input_for_load, &ctx_for_load, options).await
            })
            .await?;

        // A batch cache hit can cross the receipt expiry or a change in team opt-in.
        if track_receipt
            && !ctx
                .app_context
                .issue_receipts
                .contains((issue.team_id, issue.id))
                .await
        {
            ctx.batch_issue_cache.invalidate(&key).await;
            issue = resolve_via_id_cache(input.clone(), &ctx, options).await?;
        }

        // The only `Arc` clones were captured by this call's loader closures, which have
        // all completed (or been dropped when moka deduped them), so we uniquely own the
        // event again and can reclaim it to write back the resolved issue.
        let input = Arc::into_inner(input).expect("input Arc uniquely held after cache resolution");
        record_linked_event(ctx.budget_deadline);
        Ok(input.into_linked(issue))
    }
}

// Resolves an issue by going through the cross-batch `issue_id` cache:
// - On cache miss we run `fetch_or_create_issue` (the only place that fires
//   `created` / `reopened` alerts) and return the freshly-loaded Issue directly,
//   avoiding a redundant PK lookup.
// - On cache hit we re-read by id (cheap PK lookup) and call `maybe_reopen` so
//   suppression and reopen always see current PG state.
async fn resolve_via_id_cache(
    input: Arc<ExceptionEvent<Fingerprinted>>,
    ctx: &LinkingStage,
    options: LinkingOptions,
) -> Result<Issue, UnhandledError> {
    let key = (input.team_id(), input.fingerprint().value().to_string());
    for _ in 0..2 {
        match resolve_via_id_cache_once(&input, ctx, &key, options).await {
            Err(error) if error.is_issue_disappeared() => ctx.issue_cache.invalidate(&key).await,
            result => return result,
        }
    }
    Err(UnhandledError::IssueDisappeared)
}

async fn resolve_via_id_cache_once(
    input: &Arc<ExceptionEvent<Fingerprinted>>,
    ctx: &LinkingStage,
    key: &(i32, String),
    options: LinkingOptions,
) -> Result<Issue, UnhandledError> {
    let issue_id: Uuid = loop {
        // `try_get_with` returns only the cached `Uuid`, so the loader we run keeps its Issue here
        // and the cache-miss path skips a second `Issue::load`.
        let own_load = Arc::new(Mutex::new(OwnLoad::NotRun));
        let slot = own_load.clone();
        let app_ctx = ctx.app_context.clone();
        let cloned_input = input.clone();
        let loaded = ctx
            .issue_cache
            .try_get_with(key.clone(), async move {
                *slot.lock().expect("own_load mutex poisoned") = OwnLoad::Ran;
                let issue =
                    IssueLinker::fetch_or_create_issue(&cloned_input, &app_ctx, options).await?;
                let id = issue.id;
                *slot.lock().expect("own_load mutex poisoned") = OwnLoad::Resolved(issue);
                Ok::<Uuid, UnhandledError>(id)
            })
            .await;
        let own = std::mem::replace(
            &mut *own_load.lock().expect("own_load mutex poisoned"),
            OwnLoad::NotRun,
        );
        match (loaded, own) {
            (Ok(_), OwnLoad::Resolved(issue)) => return Ok(issue),
            (Ok(id), _) => break id,
            // Another request's loader was shed under its own limits. Loading again keeps an
            // overflow call from inheriting a main-lane shed, which Node sends to the DLQ.
            (Err(err), OwnLoad::NotRun) if err.is_shed() => continue,
            (Err(err), _) => return Err(err.into()),
        }
    };

    // Cache hit (or we were deduped against a concurrent caller). Refresh by id.
    load_and_maybe_reopen(ctx.app_context.as_ref(), key.0, issue_id, input, options)
        .await?
        .ok_or(UnhandledError::IssueDisappeared)
}

// Loads the issue by id (fast PK lookup) and runs the reopen side effects if the issue
// is currently in a non-active, non-suppressed state. Returns `None` if the cached id
// is dangling (issue was deleted), so the caller can invalidate and fall back to a full
// resolve.
async fn load_and_maybe_reopen(
    context: &AppContext,
    team_id: i32,
    issue_id: Uuid,
    event_properties: &ExceptionEvent<Fingerprinted>,
    options: LinkingOptions,
) -> Result<Option<Issue>, UnhandledError> {
    let mut conn = acquire_before(options.limits.deadline, context.posthog_pool.acquire()).await?;
    let read_started_at = Instant::now();
    let Some(issue) = Issue::load(&mut *conn, team_id, issue_id).await? else {
        return Ok(None);
    };
    drop(conn);

    let event_timestamp =
        parse_datetime_assuming_utc(event_properties.timestamp()).unwrap_or_else(|e| {
            debug!(
                event = event_properties.uuid().to_string(),
                "Failed to get event timestamp, using current time, error: {:?}", e
            );
            Utc::now()
        });
    let first_seen = issue.created_at;
    handle_existing_issue(
        context,
        issue,
        first_seen,
        event_timestamp,
        event_properties,
        options,
        read_started_at,
    )
    .await
    .map(Some)
}

async fn resolve_issue(
    context: &AppContext,
    name: String,
    description: String,
    event_timestamp: DateTime<Utc>,
    event_properties: &ExceptionEvent<Fingerprinted>,
    options: LinkingOptions,
) -> Result<Issue, UnhandledError> {
    let team_id = event_properties.team_id();
    let fingerprint = event_properties.fingerprint().value().to_string();

    // This runs only on an issue-cache miss, and once per fingerprint in a batch, so the team's
    // slot count follows its new fingerprints and not its event volume.
    let mut conn = acquire_connection(
        context.team_db_slots.as_deref(),
        &context.posthog_pool,
        team_id,
        options.limits,
    )
    .await?;
    // Fast path - just fetch the issue directly, and then reopen it if needed
    let read_started_at = Instant::now();
    if let Some(result) = Issue::load_by_fingerprint(&mut *conn, team_id, &fingerprint).await? {
        drop(conn);
        let (issue, fingerprint_first_seen) = result.into_issue();
        let first_seen = fingerprint_first_seen.unwrap_or(issue.created_at);
        return handle_existing_issue(
            context,
            issue,
            first_seen,
            event_timestamp,
            event_properties,
            options,
            read_started_at,
        )
        .await;
    }

    // Slow path - insert a new issue, and then insert the fingerprint override, rolling
    // back the transaction if the override insert fails (since that indicates someone else
    // beat us to creating this new issue). Then, possibly reopen the issue.

    let proposed_severity = event_properties.proposed_issue_severity();
    let heuristic_severity = infer_issue_severity(
        event_properties.exception_level(),
        event_properties.exception_handled(),
    );
    let mut severity_source = if proposed_severity.is_some() {
        Some(SeveritySource::Event)
    } else {
        heuristic_severity.map(|_| SeveritySource::Heuristic)
    };

    // Start a transaction, so we can roll it back on override insert failure
    let mut txn = conn.begin().await?;
    // Insert a new issue
    let issue = Issue::insert_new(
        team_id,
        name.to_string(),
        description.to_string(),
        proposed_severity.or(heuristic_severity),
        &mut *txn,
    )
    .await?;

    // Insert the fingerprint override
    let issue_override = IssueFingerprintOverride::create_or_load(
        &mut txn,
        team_id,
        &fingerprint,
        &issue,
        event_timestamp,
    )
    .await?;

    // If we actually inserted a new row for the issue override, commit the transaction,
    // saving both the issue and the override. Otherwise, rollback the transaction, and
    // use the retrieved issue override.
    if issue_override.issue_id != issue.id {
        txn.rollback().await?;
        let read_started_at = Instant::now();
        let (issue, fingerprint_first_seen) =
            Issue::load_by_fingerprint(&mut *conn, team_id, &fingerprint)
                .await?
                .ok_or(UnhandledError::IssueDisappeared)?
                .into_issue();
        drop(conn);
        let first_seen = fingerprint_first_seen.unwrap_or(issue.created_at);
        return handle_existing_issue(
            context,
            issue,
            first_seen,
            event_timestamp,
            event_properties,
            options,
            read_started_at,
        )
        .await;
    }

    let mut issue = issue;
    metrics::counter!(ISSUE_CREATED).increment(1);
    if process_event_severity(
        &mut txn,
        &context.team_manager,
        &mut issue,
        event_properties,
    )
    .await?
    {
        severity_source = Some(SeveritySource::Rule);
    }
    let assignment =
        process_event_assignment(&mut txn, &context.team_manager, &issue, event_properties).await?;

    let receipt_started_at = Instant::now();
    let receipt_updated = options.track_receipt && issue.record_receipt(&mut txn).await?;
    let processed_properties = event_properties.processed_properties(&issue);
    // Produce before the commit on purpose. A failure here rolls the transaction back, so the
    // retry re-runs this whole slow path and produces again. Committing first would leave a
    // new issue whose fingerprint state never reached ClickHouse: the retry takes the fast
    // path, finds the issue already active, and `maybe_reopen` returns false, so nothing
    // re-sends it. Moving this after the commit needs a durable outbox first.
    send_fingerprint_issue_state(
        context,
        &issue,
        &fingerprint,
        assignment.as_ref(),
        event_timestamp,
    )
    .await?;

    txn.commit().await?;
    drop(conn);
    if receipt_updated {
        metrics::counter!(ISSUE_RECEIPT_CHECKS, "outcome" => "updated").increment(1);
        let deadline = context.issue_receipts.deadline(receipt_started_at, 0);
        context
            .issue_receipts
            .remember((team_id, issue.id), deadline)
            .await;
    }

    send_issue_created_notification(
        context,
        &issue,
        assignment,
        processed_properties,
        event_properties.uuid(),
        &event_timestamp,
        severity_source,
    )
    .await?;

    Ok(issue)
}

/// Returns whether a severity rule set the issue severity.
async fn process_event_severity(
    connection: &mut PgConnection,
    team_manager: &TeamManager,
    issue: &mut Issue,
    exception_properties: &ExceptionEvent<Fingerprinted>,
) -> Result<bool, UnhandledError> {
    if exception_properties.proposed_issue_severity().is_some() {
        return Ok(false);
    }
    let processed_properties = exception_properties.processed_properties(issue);
    let Some(severity) =
        try_severity_rules(connection, team_manager, issue, &processed_properties).await?
    else {
        return Ok(false);
    };
    issue
        .apply_initial_severity(severity.to_string(), connection)
        .await?;
    Ok(true)
}

async fn handle_existing_issue(
    context: &AppContext,
    mut issue: Issue,
    first_seen: DateTime<Utc>,
    event_timestamp: DateTime<Utc>,
    event_properties: &ExceptionEvent<Fingerprinted>,
    options: LinkingOptions,
    read_started_at: Instant,
) -> Result<Issue, UnhandledError> {
    if let Some(assignment) = reopen_with_assignment(
        context,
        &mut issue,
        event_properties,
        options,
        read_started_at,
    )
    .await?
    {
        send_fingerprint_issue_state(
            context,
            &issue,
            event_properties.fingerprint().value(),
            assignment.as_ref(),
            first_seen,
        )
        .await?;
        let processed_properties = event_properties.processed_properties(&issue);
        send_issue_reopened_notification(
            context,
            &issue,
            assignment,
            processed_properties,
            event_properties.uuid(),
            &event_timestamp,
        )
        .await?;
    }
    Ok(issue)
}

/// Returns the assignment when the issue was reopened, and None when it was not.
async fn reopen_with_assignment(
    context: &AppContext,
    issue: &mut Issue,
    event_properties: &ExceptionEvent<Fingerprinted>,
    options: LinkingOptions,
    read_started_at: Instant,
) -> Result<Option<Option<Assignment>>, UnhandledError> {
    if options.track_receipt {
        let receipts = &context.issue_receipts;
        let key = (issue.team_id, issue.id);
        if !receipts.contains(key).await {
            let cached_from_read = match issue.receipt_age_ms {
                Some(age) => {
                    receipts
                        .remember(key, receipts.deadline(read_started_at, age))
                        .await
                }
                None => false,
            };
            if cached_from_read {
                metrics::counter!(ISSUE_RECEIPT_CHECKS, "outcome" => "fresh_read").increment(1);
            } else {
                loop {
                    let mut ran = false;
                    let result = receipts
                        .record_if_due(key, async {
                            ran = true;
                            let write_started_at = Instant::now();
                            let assignment = Box::pin(persist_issue_event(
                                context,
                                issue,
                                event_properties,
                                options.limits,
                                true,
                            ))
                            .await?;
                            let deadline = receipts.deadline(
                                write_started_at,
                                issue.receipt_age_ms.expect("locked receipt check sets age"),
                            );
                            Ok((assignment, deadline))
                        })
                        .await;
                    match result {
                        // A coalesced writer may have been shed under a different lane's limits.
                        Err(error) if !ran && error.is_shed() => continue,
                        result => {
                            if let Some(assignment) = result? {
                                return Ok(assignment);
                            }
                            break;
                        }
                    }
                }
                // A concurrent fingerprint may have reopened this issue while we waited.
                let mut conn =
                    acquire_before(options.limits.deadline, context.posthog_pool.acquire()).await?;
                *issue = Issue::load(&mut *conn, key.0, key.1)
                    .await?
                    .ok_or(UnhandledError::IssueDisappeared)?;
            }
        }
    }
    if !issue.can_reopen() {
        return Ok(None);
    }
    Box::pin(persist_issue_event(
        context,
        issue,
        event_properties,
        options.limits,
        false,
    ))
    .await
}

async fn persist_issue_event(
    context: &AppContext,
    issue: &mut Issue,
    event_properties: &ExceptionEvent<Fingerprinted>,
    limits: ConnectionLimits,
    record_receipt: bool,
) -> Result<Option<Option<Assignment>>, UnhandledError> {
    let wait_started = Instant::now();
    let mut conn = acquire_connection(
        context.team_db_slots.as_deref(),
        &context.posthog_pool,
        issue.team_id,
        limits,
    )
    .await?;
    if record_receipt {
        metrics::histogram!(ISSUE_RECEIPT_CONNECTION_WAIT)
            .record(wait_started.elapsed().as_secs_f64());
    }
    let mut txn = conn.begin().await?;
    let receipt_updated = record_receipt && issue.record_receipt(&mut txn).await?;
    let assignment = if issue.reopen(&mut *txn).await?.is_some() {
        Some(
            process_event_assignment(&mut txn, &context.team_manager, issue, event_properties)
                .await?,
        )
    } else {
        None
    };
    txn.commit().await?;
    if record_receipt {
        let outcome = if receipt_updated {
            "updated"
        } else {
            "not_due"
        };
        metrics::counter!(ISSUE_RECEIPT_CHECKS, "outcome" => outcome).increment(1);
    }
    Ok(assignment)
}

async fn process_event_assignment(
    conn: &mut PgConnection,
    team_manager: &TeamManager,
    issue: &Issue,
    exception_props: &ExceptionEvent<Fingerprinted>,
) -> Result<Option<Assignment>, UnhandledError> {
    let processed_properties = exception_props.processed_properties(issue);
    process_assignment(conn, team_manager, issue, &processed_properties).await
}

pub async fn process_assignment(
    conn: &mut PgConnection,
    team_manager: &TeamManager,
    issue: &Issue,
    processed_properties: &ProcessedExceptionProperties,
) -> Result<Option<Assignment>, UnhandledError> {
    let new_assignment =
        try_assignment_rules(conn, team_manager, issue.clone(), processed_properties).await?;

    let assignment = if let Some(new_assignment) = new_assignment {
        Some(new_assignment.apply(&mut *conn, issue.id).await?)
    } else {
        issue.get_assignments(&mut *conn).await?.first().cloned()
    };

    Ok(assignment)
}
