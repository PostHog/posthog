mod rule;

use std::{
    collections::{HashMap, HashSet},
    sync::Arc,
    time::{Duration, Instant},
};

use chrono::Utc;
use common_redis::{
    CompressionConfig, CustomRedisError, RedisClient, RedisValueFormat, ScriptRunner,
};
use futures::stream::{self, StreamExt};
use metrics::counter;
use serde_json::Value;
use tracing::warn;
use uuid::Uuid;

use crate::{
    app_context::AppContext,
    error::UnhandledError,
    metric_consts::{
        ADAPTIVE_INGESTION_EVENTS, ADAPTIVE_INGESTION_RECONNECTS, ADAPTIVE_INGESTION_STAGE,
    },
    modes::processing::{
        config::ProcessingConfig,
        ledger::{Ledger, Window, WindowCounts},
        redis_heal::{self, HealGate, TimeoutWatch},
        rules::rate_limit::RateLimitSettings,
    },
    stages::pipeline::RateCheckedPipelineItem,
    types::{
        batch::Batch,
        exception_event::{ExceptionEvent, RateChecked},
        stage::{Stage, StageResult},
    },
};

use rule::{Reading, Thresholds, MAX_HISTORY_DAYS};

const MAX_CONCURRENT_TEAMS: usize = 256;

const RECENT: Window = Window {
    width_seconds: 300,
    buckets: 12,
    per_issue: true,
};
const HOURLY: Window = Window {
    width_seconds: 3_600,
    buckets: 24,
    per_issue: true,
};
const DAILY: Window = Window {
    width_seconds: 86_400,
    buckets: 29,
    per_issue: false,
};

const SEEN: &str = "seen";
const OVER_ISSUE_LINE: &str = "over_issue_line";
const OVER_PROJECT_LINE: &str = "over_project_line";
const NO_BASELINE: &str = "no_baseline";
const ERROR: &str = "error";

/// Events per outcome, as counted by `cymbal_adaptive_ingestion_events_total`.
type Outcomes = HashMap<&'static str, u64>;

pub struct AdaptiveIngestionRuntime {
    redis: Arc<dyn ScriptRunner>,
    thresholds: Thresholds,
    min_history_days: usize,
    shadow_team_percent: u8,
    ledger: Ledger,
    heal_gate: HealGate,
    timeout_watch: TimeoutWatch,
}

impl AdaptiveIngestionRuntime {
    pub async fn from_config(
        config: &ProcessingConfig,
    ) -> Result<Option<Arc<Self>>, UnhandledError> {
        match config.adaptive_ingestion_mode.as_str() {
            "off" => return Ok(None),
            "shadow" => {}
            other => {
                return Err(UnhandledError::Other(format!(
                    "invalid ADAPTIVE_INGESTION_MODE: {other}"
                )))
            }
        }
        let thresholds = Thresholds {
            issue_hour: config.adaptive_ingestion_issue_hour_multiple,
            issue_day: config.adaptive_ingestion_issue_day_multiple,
            project_day: config.adaptive_ingestion_project_day_multiple,
        };
        if !thresholds.is_valid() {
            return Err(UnhandledError::Other(
                "invalid adaptive ingestion thresholds".into(),
            ));
        }
        let min_history_days = config.adaptive_ingestion_min_history_days;
        if !(1..=MAX_HISTORY_DAYS).contains(&min_history_days) {
            return Err(UnhandledError::Other(format!(
                "invalid ADAPTIVE_INGESTION_MIN_HISTORY_DAYS: {min_history_days}"
            )));
        }
        let shadow_team_percent = config.adaptive_ingestion_shadow_team_percent;
        if shadow_team_percent > 100 {
            return Err(UnhandledError::Other(format!(
                "invalid ADAPTIVE_INGESTION_SHADOW_TEAM_PERCENT: {shadow_team_percent}"
            )));
        }
        let timeout = |ms: u64| (ms != 0).then(|| Duration::from_millis(ms));
        let redis = RedisClient::with_config(
            config.issue_buckets_redis_url.clone(),
            CompressionConfig::disabled(),
            RedisValueFormat::Utf8,
            timeout(config.redis_response_timeout_ms),
            timeout(config.redis_connection_timeout_ms),
        )
        .await?;
        Ok(Some(Arc::new(Self::new(
            Arc::new(redis),
            thresholds,
            min_history_days,
            shadow_team_percent,
        ))))
    }

    fn new(
        redis: Arc<dyn ScriptRunner>,
        thresholds: Thresholds,
        min_history_days: usize,
        shadow_team_percent: u8,
    ) -> Self {
        Self {
            redis,
            thresholds,
            min_history_days,
            shadow_team_percent,
            ledger: Ledger {
                windows: vec![RECENT, HOURLY, DAILY],
            },
            heal_gate: HealGate::new(),
            timeout_watch: TimeoutWatch::default(),
        }
    }
}

/// A project is in the shadow rollout by its ID alone, so that a query can select the same projects with
/// `team_id % 100`, and so that the measurement does not depend on which projects turned the setting on.
fn enabled_for(
    team_id: i32,
    settings: &HashMap<i32, RateLimitSettings>,
    shadow_team_percent: u8,
) -> bool {
    team_id.rem_euclid(100) < i32::from(shadow_team_percent)
        || settings
            .get(&team_id)
            .is_some_and(|setting| setting.adaptive_ingestion_enabled)
}

#[derive(Debug, Clone, Copy, PartialEq, Default)]
struct Verdict {
    reading: Option<Reading>,
    over_issue_line: bool,
    over_project_line: bool,
}

/// `issues` holds, per event of the team in batch order, the index of its issue in the ledger call.
fn decide_team(
    thresholds: &Thresholds,
    min_history_days: usize,
    now: i64,
    counts: &[WindowCounts],
    issues: &[usize],
) -> Vec<Verdict> {
    let (recent, hourly, daily) = (&counts[0], &counts[1], &counts[2]);
    let previous_days = &daily.team.counts[1..];
    let baseline = rule::typical_day(previous_days, min_history_days);
    let mut project_day = hourly.team.rolling(now);
    let mut issue_hour: Vec<f64> = recent.issues.iter().map(|s| s.rolling(now)).collect();
    let mut issue_day: Vec<f64> = hourly.issues.iter().map(|s| s.rolling(now)).collect();

    // The ledger counts include the whole batch. Walking it backwards gives each event the counts at its own
    // position, so the first events of a batch that crosses a line stay under it.
    let mut verdicts: Vec<Verdict> = issues
        .iter()
        .rev()
        .map(|&issue| {
            let reading = baseline.map(|baseline| Reading {
                typical_day: baseline.typical_day,
                history_days: baseline.history_days,
                issue_hour: issue_hour[issue],
                issue_day: issue_day[issue],
                project_day,
            });
            project_day -= 1.0;
            issue_hour[issue] -= 1.0;
            issue_day[issue] -= 1.0;
            Verdict {
                reading,
                over_issue_line: reading.is_some_and(|r| thresholds.over_issue_line(&r)),
                over_project_line: reading.is_some_and(|r| thresholds.over_project_line(&r)),
            }
        })
        .collect();
    verdicts.reverse();
    verdicts
}

async fn apply_shadow(
    runtime: &Arc<AdaptiveIngestionRuntime>,
    settings: &HashMap<i32, RateLimitSettings>,
    now: i64,
    items: &mut [RateCheckedPipelineItem],
) -> Outcomes {
    let mut teams: HashMap<i32, Vec<(usize, Uuid)>> = HashMap::new();
    for (idx, item) in items.iter().enumerate() {
        let Ok(event) = item else { continue };
        if enabled_for(event.team_id(), settings, runtime.shadow_team_percent) {
            teams
                .entry(event.team_id())
                .or_default()
                .push((idx, event.issue().id));
        }
    }

    let outcomes: Vec<_> = stream::iter(teams.into_iter().map(|(team_id, events)| {
        let runtime = Arc::clone(runtime);
        async move {
            let mut issue_counts: Vec<(Uuid, u32)> = Vec::new();
            let mut positions: HashMap<Uuid, usize> = HashMap::new();
            let issues: Vec<usize> = events
                .iter()
                .map(|(_, issue_id)| {
                    let position = *positions.entry(*issue_id).or_insert_with(|| {
                        issue_counts.push((*issue_id, 0));
                        issue_counts.len() - 1
                    });
                    issue_counts[position].1 += 1;
                    position
                })
                .collect();
            let verdicts = runtime
                .ledger
                .record(runtime.redis.as_ref(), team_id, now, &issue_counts)
                .await
                .map(|counts| {
                    decide_team(
                        &runtime.thresholds,
                        runtime.min_history_days,
                        now,
                        &counts,
                        &issues,
                    )
                });
            (team_id, events, verdicts)
        }
    }))
    .buffer_unordered(MAX_CONCURRENT_TEAMS)
    .collect()
    .await;

    let mut outcome_counts = Outcomes::new();
    let mut timeouts = 0;
    for (team_id, events, verdicts) in outcomes {
        let verdicts = match verdicts {
            Ok(verdicts) => verdicts,
            Err(err) => {
                warn!(team_id, "adaptive ingestion counters failed open: {err}");
                *outcome_counts.entry(ERROR).or_default() += events.len() as u64;
                if matches!(err, CustomRedisError::Timeout) {
                    timeouts += 1;
                }
                if redis_heal::is_connection_error(&err) {
                    let redis = Arc::clone(&runtime.redis);
                    runtime
                        .heal_gate
                        .spawn_heal(async move { redis.heal().await });
                }
                continue;
            }
        };
        for ((idx, _), verdict) in events.into_iter().zip(verdicts) {
            let outcomes = [
                (SEEN, true),
                (NO_BASELINE, verdict.reading.is_none()),
                (OVER_ISSUE_LINE, verdict.over_issue_line),
                (OVER_PROJECT_LINE, verdict.over_project_line),
            ];
            for (outcome, _) in outcomes.into_iter().filter(|(_, holds)| *holds) {
                *outcome_counts.entry(outcome).or_default() += 1;
            }
            if let (Ok(event), Some(reading)) = (&mut items[idx], verdict.reading) {
                stamp(event, &reading);
            }
        }
    }
    if runtime
        .timeout_watch
        .should_reconnect(Instant::now(), timeouts)
    {
        warn!("adaptive ingestion replaces its Redis connection after repeated timeouts");
        counter!(ADAPTIVE_INGESTION_RECONNECTS).increment(1);
        let redis = Arc::clone(&runtime.redis);
        tokio::spawn(async move {
            redis.reconnect().await;
        });
    }
    for (outcome, count) in &outcome_counts {
        counter!(ADAPTIVE_INGESTION_EVENTS, "outcome" => *outcome).increment(*count);
    }
    outcome_counts
}

/// The lines are not stored: a query applies any threshold to the ratios.
fn stamp(event: &mut ExceptionEvent<RateChecked>, reading: &Reading) {
    for (name, value) in [
        ("typical_day", reading.typical_day),
        ("issue_hour_ratio", reading.issue_hour_ratio()),
        ("issue_day_ratio", reading.issue_day_ratio()),
        ("project_day_ratio", reading.project_day_ratio()),
    ] {
        event.props.insert(
            format!("$adaptive_ingestion_{name}"),
            Value::from((value * 100.0).round() / 100.0),
        );
    }
    event.props.insert(
        "$adaptive_ingestion_history_days".to_string(),
        Value::from(reading.history_days),
    );
}

#[derive(Clone)]
pub struct AdaptiveIngestionStage {
    ctx: Arc<AppContext>,
}

impl From<&Arc<AppContext>> for AdaptiveIngestionStage {
    fn from(ctx: &Arc<AppContext>) -> Self {
        Self {
            ctx: Arc::clone(ctx),
        }
    }
}

impl Stage for AdaptiveIngestionStage {
    type Input = RateCheckedPipelineItem;
    type Output = RateCheckedPipelineItem;

    fn name(&self) -> &'static str {
        ADAPTIVE_INGESTION_STAGE
    }

    async fn process(self, batch: Batch<Self::Input>) -> StageResult<Self> {
        let Some(runtime) = self.ctx.adaptive_ingestion.as_ref() else {
            return Ok(batch);
        };
        let mut items: Vec<RateCheckedPipelineItem> = batch.into();
        let team_ids: HashSet<i32> = items
            .iter()
            .filter_map(|item| item.as_ref().ok().map(ExceptionEvent::team_id))
            .collect();
        if team_ids.is_empty() {
            return Ok(Batch::from(items));
        }
        let settings = self
            .ctx
            .team_manager
            .get_rate_limit_settings(&self.ctx.posthog_pool, team_ids)
            .await;
        apply_shadow(runtime, &settings, Utc::now().timestamp(), &mut items).await;
        Ok(Batch::from(items))
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::{
        issue_resolution::{Issue, IssueStatus},
        modes::processing::{
            ledger::Series,
            types::{
                exception_event::{Linked, ResolvedMetadata, SelectedFingerprint},
                ExceptionList,
            },
        },
        test_support::{start_redis, FakeRunner},
    };

    const THRESHOLDS: Thresholds = Thresholds {
        issue_hour: 12.0,
        issue_day: 2.0,
        project_day: 3.0,
    };

    fn event(team_id: i32, issue_id: Uuid) -> RateCheckedPipelineItem {
        Ok(ExceptionEvent {
            uuid: Uuid::now_v7(),
            team_id,
            timestamp: String::new(),
            exception_list: ExceptionList(vec![]),
            debug_images: vec![],
            props: HashMap::new(),
            proposed_issue_name: None,
            proposed_issue_description: None,
            proposed_issue_severity: None,
            state: Linked {
                metadata: ResolvedMetadata {
                    sources: vec![],
                    types: vec![],
                    messages: vec![],
                    functions: vec![],
                    handled: false,
                    release: None,
                },
                fingerprint: SelectedFingerprint::manual("example-fingerprint".into()),
                issue: Issue {
                    id: issue_id,
                    team_id,
                    status: IssueStatus::Active,
                    severity: None,
                    name: None,
                    description: None,
                    created_at: Utc::now(),
                    receipt_age_ms: None,
                    latest_release_id: None,
                    latest_release_created_at: None,
                    resolved_until: None,
                },
            },
        }
        .into_rate_checked())
    }

    fn runtime(redis: Arc<dyn ScriptRunner>) -> Arc<AdaptiveIngestionRuntime> {
        Arc::new(AdaptiveIngestionRuntime::new(redis, THRESHOLDS, 14, 0))
    }

    fn enabled() -> HashMap<i32, RateLimitSettings> {
        let setting = RateLimitSettings {
            adaptive_ingestion_enabled: true,
            ..Default::default()
        };
        HashMap::from([(7, setting)])
    }

    fn property<'a>(item: &'a RateCheckedPipelineItem, name: &str) -> Option<&'a Value> {
        item.as_ref()
            .unwrap()
            .props
            .get(&format!("$adaptive_ingestion_{name}"))
    }

    fn series(window: Window, newest: u64) -> Series {
        let mut counts = vec![0; window.buckets + 1];
        counts[0] = newest;
        Series { window, counts }
    }

    #[test]
    fn only_the_events_past_a_line_in_a_batch_are_over_it() {
        let mut days = series(DAILY, 0);
        days.counts[1..].fill(240);
        let counts = [
            WindowCounts {
                team: series(RECENT, 0),
                active_issues: vec![],
                issues: vec![series(RECENT, 10), series(RECENT, 2)],
            },
            WindowCounts {
                team: series(HOURLY, 722),
                active_issues: vec![],
                issues: vec![series(HOURLY, 482), series(HOURLY, 2)],
            },
            WindowCounts {
                team: days,
                active_issues: vec![],
                issues: vec![],
            },
        ];

        let verdicts = decide_team(&THRESHOLDS, 14, 0, &counts, &[0, 0, 1, 0, 0, 1]);

        let over_issue: Vec<bool> = verdicts.iter().map(|v| v.over_issue_line).collect();
        assert_eq!(over_issue, [false, false, false, true, true, false]);
        let over_project: Vec<bool> = verdicts.iter().map(|v| v.over_project_line).collect();
        assert_eq!(over_project, [false, false, false, false, true, true]);
        assert_eq!(verdicts[5].reading.unwrap().issue_day, 2.0);
    }

    #[test]
    fn the_rollout_includes_a_share_of_projects_whatever_their_setting() {
        let off = HashMap::new();
        assert!(!enabled_for(7, &off, 0));
        assert!(enabled_for(7, &enabled(), 0));
        assert!(enabled_for(104, &off, 5));
        assert!(!enabled_for(105, &off, 5));
        assert!(enabled_for(199, &off, 100));
    }

    #[tokio::test]
    async fn keeps_every_event_unmarked_when_redis_fails() {
        let issue = Uuid::now_v7();
        let mut items = vec![event(7, issue), event(8, issue)];

        let outcomes =
            apply_shadow(&runtime(FakeRunner::failing()), &enabled(), 0, &mut items).await;

        assert_eq!(outcomes, HashMap::from([(ERROR, 1)]));
        assert!(items
            .iter()
            .all(|item| item.as_ref().unwrap().props.is_empty()));
    }

    #[tokio::test]
    async fn replaces_the_connection_when_many_counter_calls_time_out() {
        let issue = Uuid::now_v7();
        let redis = FakeRunner::failing();
        let every_project = Arc::new(AdaptiveIngestionRuntime::new(
            redis.clone(),
            THRESHOLDS,
            14,
            100,
        ));

        let mut one_project = vec![event(7, issue)];
        apply_shadow(&every_project, &HashMap::new(), 0, &mut one_project).await;
        tokio::task::yield_now().await;
        assert_eq!(redis.reconnects(), 0);

        let mut many_projects: Vec<_> = (100..120).map(|team| event(team, issue)).collect();
        apply_shadow(&every_project, &HashMap::new(), 0, &mut many_projects).await;
        tokio::task::yield_now().await;
        assert_eq!(redis.reconnects(), 1);
    }

    #[tokio::test]
    #[ignore = "requires Docker for Redis container"]
    async fn marks_a_surging_issue_once_the_project_has_a_typical_day() {
        let (redis, _container) = start_redis().await;
        let runtime = runtime(redis.clone());
        let (steady, surging) = (Uuid::now_v7(), Uuid::now_v7());
        let day = 86_400;

        let mut first_day = vec![event(7, steady)];
        let outcomes = apply_shadow(&runtime, &enabled(), 0, &mut first_day).await;
        assert_eq!(outcomes, HashMap::from([(SEEN, 1), (NO_BASELINE, 1)]));
        assert!(first_day[0].as_ref().unwrap().props.is_empty());

        for past in 1..14 {
            let mut items: Vec<_> = (0..240).map(|_| event(7, steady)).collect();
            apply_shadow(&runtime, &enabled(), past * day, &mut items).await;
        }

        let mut items: Vec<_> = (0..130).map(|_| event(7, surging)).collect();
        items.push(event(7, steady));
        items.push(event(8, surging));
        let outcomes = apply_shadow(&runtime, &enabled(), 14 * day, &mut items).await;

        // 13 days of 240 and one day of 1 give a typical day of 240, so a typical hour of 10 and a line at 120.
        assert_eq!(property(&items[0], "typical_day"), Some(&240.0.into()));
        assert_eq!(property(&items[0], "history_days"), Some(&14.into()));
        assert_eq!(
            property(&items[119], "issue_hour_ratio"),
            Some(&12.0.into())
        );
        assert_eq!(
            property(&items[120], "issue_hour_ratio"),
            Some(&12.1.into())
        );
        assert_eq!(
            property(&items[130], "project_day_ratio"),
            Some(&1.55.into())
        );
        assert!(items[131].as_ref().unwrap().props.is_empty());
        assert_eq!(
            outcomes,
            HashMap::from([(SEEN, 131), (OVER_ISSUE_LINE, 10)])
        );
    }
}
