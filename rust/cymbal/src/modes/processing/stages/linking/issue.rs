use std::{
    sync::{Arc, Mutex},
    time::Instant,
};

use chrono::{DateTime, Utc};
use common_types::format::parse_datetime_assuming_utc;
use sqlx::{Acquire, PgConnection};
use tracing::debug;
use uuid::Uuid;

use crate::core::types::{frames::releases::ReleaseInfo, notification::SeveritySource};
use crate::{
    app_context::AppContext,
    error::{contain_failure, UnhandledError},
    issue_resolution::{
        infer_issue_severity, send_fingerprint_issue_state, send_issue_created_notification,
        send_issue_reopened_notification, Issue, IssueFingerprintOverride, ReleaseCheck,
    },
    metric_consts::{
        ISSUE_CREATED, ISSUE_LINKER_OPERATOR, ISSUE_RECEIPT_CHECKS, ISSUE_RECEIPT_CONNECTION_WAIT,
        ISSUE_REOPEN_SKIPPED,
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
    Resolved(LoadedIssue),
}

#[derive(Clone)]
pub struct LoadedIssue {
    pub issue: Issue,
    pub first_seen: DateTime<Utc>,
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
    ) -> Result<LoadedIssue, UnhandledError> {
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
        // Each event's own release is then applied in `apply_event_release`.
        let input_for_load = input.clone();
        let ctx_for_load = ctx.clone();
        let mut loaded: LoadedIssue = ctx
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
                .contains((loaded.issue.team_id, loaded.issue.id))
                .await
        {
            ctx.batch_issue_cache.invalidate(&key).await;
            loaded = resolve_via_id_cache(input.clone(), &ctx, options).await?;
        }
        let issue = apply_event_release(&ctx, loaded, &input).await?;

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
//   `created` alerts) and return the freshly-loaded Issue directly,
//   avoiding a redundant PK lookup.
// - On cache hit we re-read by id (cheap PK lookup) so
//   suppression and reopen always see current PG state.
async fn resolve_via_id_cache(
    input: Arc<ExceptionEvent<Fingerprinted>>,
    ctx: &LinkingStage,
    options: LinkingOptions,
) -> Result<LoadedIssue, UnhandledError> {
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
) -> Result<LoadedIssue, UnhandledError> {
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
                let resolved =
                    IssueLinker::fetch_or_create_issue(&cloned_input, &app_ctx, options).await?;
                let id = resolved.issue.id;
                *slot.lock().expect("own_load mutex poisoned") = OwnLoad::Resolved(resolved);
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
    load_by_id(ctx.app_context.as_ref(), key.0, issue_id, options)
        .await?
        .ok_or(UnhandledError::IssueDisappeared)
}

// Loads the issue by id (fast PK lookup) and records its receipt when one is due. Returns `None`
// if the cached id is dangling (issue was deleted), so the caller can invalidate and fall back to
// a full resolve.
async fn load_by_id(
    context: &AppContext,
    team_id: i32,
    issue_id: Uuid,
    options: LinkingOptions,
) -> Result<Option<LoadedIssue>, UnhandledError> {
    let mut conn = acquire_before(options.limits.deadline, context.posthog_pool.acquire()).await?;
    let read_started_at = Instant::now();
    let Some(issue) = Issue::load(&mut *conn, team_id, issue_id).await? else {
        return Ok(None);
    };
    drop(conn);

    let first_seen = issue.created_at;
    handle_existing_issue(context, issue, first_seen, options, read_started_at)
        .await
        .map(Some)
}

// Applies this event's release to its issue. Events of a fingerprint share the issue loaded for
// the batch, so the decision runs per event, against the newest state this batch wrote.
async fn apply_event_release(
    ctx: &LinkingStage,
    loaded: LoadedIssue,
    input: &Arc<ExceptionEvent<Fingerprinted>>,
) -> Result<Issue, UnhandledError> {
    let first_seen = loaded.first_seen;
    let issue = ctx.batch_issue_state.current(loaded.issue);
    let release = input.release();
    let check = issue.release_check(release.map(ReleaseInfo::created_at));
    match check {
        ReleaseCheck::Unchanged => return Ok(issue),
        ReleaseCheck::StaysResolved => {
            metrics::counter!(ISSUE_REOPEN_SKIPPED, "reason" => "older_release").increment(1);
            return Ok(issue);
        }
        ReleaseCheck::RecordRelease | ReleaseCheck::Reopen => {}
    }

    let context = ctx.app_context.clone();
    let input = input.clone();
    let limits = ctx.limits;
    ctx.batch_issue_state
        .apply_write(issue, release.map(ReleaseInfo::id), |issue| async move {
            Box::pin(write_release(
                context.as_ref(),
                issue,
                first_seen,
                &input,
                check,
                limits,
            ))
            .await
        })
        .await
}

async fn write_release(
    context: &AppContext,
    mut issue: Issue,
    first_seen: DateTime<Utc>,
    event_properties: &ExceptionEvent<Fingerprinted>,
    check: ReleaseCheck,
    limits: ConnectionLimits,
) -> Result<Issue, UnhandledError> {
    let event_timestamp =
        parse_datetime_assuming_utc(event_properties.timestamp()).unwrap_or_else(|e| {
            debug!(
                event = event_properties.uuid().to_string(),
                "Failed to get event timestamp, using current time, error: {:?}", e
            );
            Utc::now()
        });
    // A reopen changes the issue's status, so it takes a team slot like the other status writes.
    // Recording a release leaves the status alone. A refused slot would return the event and mark
    // the team hot, so that write takes its connection outside the cap and keeps only the deadline.
    // A resolve that lands after the batch loaded the issue can turn that write into a reopen,
    // which then runs without a slot.
    let slots = match check {
        ReleaseCheck::Reopen => context.team_db_slots.as_deref(),
        _ => None,
    };
    let mut conn = acquire_connection(
        slots,
        &context.posthog_pool,
        event_properties.team_id(),
        limits,
    )
    .await?;
    let mut txn = Acquire::begin(&mut *conn).await?;
    let Some(reopened) = issue
        .apply_release(&mut *txn, event_properties.release())
        .await?
    else {
        txn.commit().await?;
        return Ok(issue);
    };
    let assignment =
        process_event_assignment(&mut txn, &context.team_manager, &issue, event_properties).await?;
    txn.commit().await?;

    send_fingerprint_issue_state(
        context,
        &issue,
        event_properties.fingerprint().value(),
        assignment.as_ref(),
        first_seen,
    )
    .await?;
    let processed_properties: ProcessedExceptionProperties =
        event_properties.processed_properties(&issue);
    drop(conn);
    send_issue_reopened_notification(
        context,
        &issue,
        assignment,
        processed_properties,
        event_properties.uuid(),
        &event_timestamp,
        reopened,
    )
    .await?;

    Ok(issue)
}

async fn resolve_issue(
    context: &AppContext,
    name: String,
    description: String,
    event_timestamp: DateTime<Utc>,
    event_properties: &ExceptionEvent<Fingerprinted>,
    options: LinkingOptions,
) -> Result<LoadedIssue, UnhandledError> {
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
    // Fast path - just fetch the issue directly
    let read_started_at = Instant::now();
    if let Some(result) = Issue::load_by_fingerprint(&mut *conn, team_id, &fingerprint).await? {
        drop(conn);
        let (issue, fingerprint_first_seen) = result.into_issue();
        let first_seen = fingerprint_first_seen.unwrap_or(issue.created_at);
        return handle_existing_issue(context, issue, first_seen, options, read_started_at).await;
    }

    // Slow path - insert a new issue, and then insert the fingerprint override, rolling
    // back the transaction if the override insert fails (since that indicates someone else
    // beat us to creating this new issue).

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
        event_properties.release(),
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
        return handle_existing_issue(context, issue, first_seen, options, read_started_at).await;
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
    // path, finds the issue already active, and `apply_release` does not reopen it, so nothing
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

    Ok(LoadedIssue {
        issue,
        first_seen: event_timestamp,
    })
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

// Records the receipt of an existing issue when one is due. The reopen is not decided here,
// because `apply_event_release` decides it for each event from that event's release.
async fn handle_existing_issue(
    context: &AppContext,
    mut issue: Issue,
    first_seen: DateTime<Utc>,
    options: LinkingOptions,
    read_started_at: Instant,
) -> Result<LoadedIssue, UnhandledError> {
    if options.track_receipt {
        track_receipt(context, &mut issue, options.limits, read_started_at).await?;
    }
    Ok(LoadedIssue { issue, first_seen })
}

async fn track_receipt(
    context: &AppContext,
    issue: &mut Issue,
    limits: ConnectionLimits,
    read_started_at: Instant,
) -> Result<(), UnhandledError> {
    let receipts = &context.issue_receipts;
    let key = (issue.team_id, issue.id);
    if receipts.contains(key).await {
        return Ok(());
    }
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
        return Ok(());
    }
    loop {
        let mut ran = false;
        let result = receipts
            .record_if_due(key, async {
                ran = true;
                let write_started_at = Instant::now();
                Box::pin(persist_receipt(context, issue, limits)).await?;
                let deadline = receipts.deadline(
                    write_started_at,
                    issue.receipt_age_ms.expect("locked receipt check sets age"),
                );
                Ok(((), deadline))
            })
            .await;
        match result {
            // A coalesced writer may have been shed under a different lane's limits.
            Err(error) if !ran && error.is_shed() => continue,
            result => {
                if result?.is_some() {
                    return Ok(());
                }
                break;
            }
        }
    }
    // A concurrent fingerprint may have reopened this issue while we waited.
    let mut conn = acquire_before(limits.deadline, context.posthog_pool.acquire()).await?;
    *issue = Issue::load(&mut *conn, key.0, key.1)
        .await?
        .ok_or(UnhandledError::IssueDisappeared)?;
    Ok(())
}

async fn persist_receipt(
    context: &AppContext,
    issue: &mut Issue,
    limits: ConnectionLimits,
) -> Result<(), UnhandledError> {
    let wait_started = Instant::now();
    let mut conn = acquire_connection(
        context.team_db_slots.as_deref(),
        &context.posthog_pool,
        issue.team_id,
        limits,
    )
    .await?;
    metrics::histogram!(ISSUE_RECEIPT_CONNECTION_WAIT).record(wait_started.elapsed().as_secs_f64());
    let mut txn = conn.begin().await?;
    let receipt_updated = issue.record_receipt(&mut txn).await?;
    txn.commit().await?;
    let outcome = if receipt_updated {
        "updated"
    } else {
        "not_due"
    };
    metrics::counter!(ISSUE_RECEIPT_CHECKS, "outcome" => outcome).increment(1);
    Ok(())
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
