//! `metric-rules-window.ts`: windowed teams sum their tallies per series across batches, and every team's payload is split to fit one request.

use std::collections::HashMap;
use std::sync::{Arc, Mutex, Weak};
use std::time::Duration;

use tokio::sync::{watch, OwnedMutexGuard};
use tokio::task::JoinHandle;

use super::compile::CompiledMetricRule;
use super::emitter::MetricsEmitter;
use super::ordered::InsertionMap;
use super::otlp_payload::build_metric_rules_otlp_payload;
use super::tally::{BatchTallies, MetricTallyEntry};
use crate::js::{json_stringify, JsValue};
use crate::rate_limiter::Clock;

/// The payload stamps points on 10 s boundaries, so window starts must land on them.
const WINDOW_STEP_MS: f64 = 10_000.0;

pub const DEFAULT_METRIC_RULES_WINDOW_MS: f64 = 60_000.0;

/// Under capture-logs' default 2 MiB body limit, with room for headers and the token.
pub const MAX_METRIC_RULES_REQUEST_BYTES: usize = 1_500_000;

#[derive(Debug, Clone, Default)]
pub struct MetricRuleTeamTallies {
    pub token: String,
    pub rules: Vec<CompiledMetricRule>,
    pub tallies: BatchTallies,
}

#[derive(Debug)]
pub struct MetricRuleWindowFlush {
    pub team_id: i64,
    pub window_start_ms: f64,
    pub batch: MetricRuleTeamTallies,
}

pub fn normalize_metric_rules_window_ms(window_ms: f64) -> f64 {
    if !window_ms.is_finite() || window_ms <= 0.0 {
        return DEFAULT_METRIC_RULES_WINDOW_MS;
    }
    // `Math.round` rounds a half up.
    (window_ms / WINDOW_STEP_MS + 0.5).floor().max(1.0) * WINDOW_STEP_MS
}

/// A rule edited mid-window must not merge counter tallies into histogram ones, so each shape gets its own key.
fn rule_shape_key(rule: &CompiledMetricRule) -> String {
    json_stringify(&JsValue::Array(vec![
        JsValue::string(&rule.id),
        JsValue::String(rule.metric_name.clone()),
        rule.value_attribute
            .clone()
            .map_or(JsValue::Null, JsValue::String),
        JsValue::Array(rule.group_by.iter().cloned().map(JsValue::String).collect()),
    ]))
}

fn merge_entry(target: &mut MetricTallyEntry, source: &MetricTallyEntry) {
    target.count += source.count;
    target.sum += source.sum;
    if let (Some(t), Some(s)) = (&mut target.bucket_counts, &source.bucket_counts) {
        for (i, count) in t.iter_mut().enumerate() {
            *count += s.get(i).copied().unwrap_or(0);
        }
    }
    if target.exemplar_trace_id.is_none() && source.exemplar_trace_id.is_some() {
        target.exemplar_trace_id = source.exemplar_trace_id.clone();
        target.exemplar_span_id = source.exemplar_span_id.clone();
    }
}

#[derive(Default)]
struct PendingTeam {
    token: String,
    rules: InsertionMap<CompiledMetricRule>,
    tallies: BatchTallies,
}

/// Every pod writes the same series, so a series gets pods × 3600 / window points an hour.
pub struct MetricRulesWindowAggregator {
    window_ms: f64,
    window_start_ms: Option<f64>,
    pending: Vec<(i64, PendingTeam)>,
    pending_index: HashMap<i64, usize>,
}

impl MetricRulesWindowAggregator {
    pub fn new(window_ms: f64) -> Self {
        Self {
            window_ms: normalize_metric_rules_window_ms(window_ms),
            window_start_ms: None,
            pending: Vec::new(),
            pending_index: HashMap::new(),
        }
    }

    pub fn window_ms(&self) -> f64 {
        self.window_ms
    }

    pub fn has_pending(&self) -> bool {
        !self.pending.is_empty()
    }

    pub fn add(&mut self, team_id: i64, batch: &MetricRuleTeamTallies, now_ms: f64) {
        let window_ms = self.window_ms;
        self.window_start_ms
            .get_or_insert_with(|| (now_ms / window_ms).floor() * window_ms);
        let len = self.pending.len();
        let slot = *self.pending_index.entry(team_id).or_insert(len);
        if slot == len {
            self.pending.push((team_id, PendingTeam::default()));
        }
        let team = &mut self.pending[slot].1;
        team.token = batch.token.clone();
        team.tallies.value_skipped += batch.tallies.value_skipped;
        team.tallies.eval_errors += batch.tallies.eval_errors;

        for rule in &batch.rules {
            let Some(rule_tallies) = batch.tallies.by_rule.get(&rule.id) else {
                continue;
            };
            if rule_tallies.is_empty() {
                continue;
            }
            let key = rule_shape_key(rule);
            team.rules.get_or_insert_with(&key, || CompiledMetricRule {
                id: key.clone(),
                ..rule.clone()
            });
            let target = team
                .tallies
                .by_rule
                .get_or_insert_with(&key, InsertionMap::new);
            for (label_key, entry) in rule_tallies.iter() {
                match target.get_mut(label_key) {
                    Some(existing) => merge_entry(existing, entry),
                    None => {
                        target.insert(label_key, entry.clone());
                    }
                }
            }
            if let Some(overflow) = batch.tallies.series_overflow.get(&rule.id) {
                if *overflow > 0 {
                    *team.tallies.series_overflow.get_or_insert_with(&key, || 0) += overflow;
                }
            }
        }
    }

    /// When the open window expires, or `None` when nothing is pending.
    pub fn closes_at_ms(&self) -> Option<f64> {
        self.window_start_ms.map(|start| start + self.window_ms)
    }

    pub fn take_closed(&mut self, now_ms: f64) -> Vec<MetricRuleWindowFlush> {
        match self.closes_at_ms() {
            Some(closes_at) if now_ms >= closes_at => self.take_all(),
            _ => Vec::new(),
        }
    }

    pub fn take_all(&mut self) -> Vec<MetricRuleWindowFlush> {
        let pending = std::mem::take(&mut self.pending);
        self.pending_index.clear();
        let Some(window_start_ms) = self.window_start_ms.take() else {
            return Vec::new();
        };
        pending
            .into_iter()
            .map(|(team_id, team)| MetricRuleWindowFlush {
                team_id,
                window_start_ms,
                batch: MetricRuleTeamTallies {
                    token: team.token,
                    rules: team.rules.values().cloned().collect(),
                    tallies: team.tallies,
                },
            })
            .collect()
    }
}

/// Halves the tallies until each payload fits `max_bytes`. A single label set over the limit is sent alone, for capture to reject.
pub fn build_size_bounded_payloads(
    rules: &[CompiledMetricRule],
    tallies: &BatchTallies,
    time_ms: f64,
    max_bytes: usize,
) -> Vec<JsValue> {
    let Some(payload) = build_metric_rules_otlp_payload(rules, tallies, time_ms) else {
        return Vec::new();
    };
    if json_stringify(&payload).len() <= max_bytes {
        return vec![payload];
    }
    let entries: Vec<(&str, &str, &MetricTallyEntry)> = tallies
        .by_rule
        .iter()
        .flat_map(|(rule_id, rule_tallies)| {
            rule_tallies
                .iter()
                .map(move |(label_key, entry)| (rule_id, label_key, entry))
        })
        .collect();
    if entries.len() <= 1 {
        return vec![payload];
    }
    let half = entries.len().div_ceil(2);
    [&entries[..half], &entries[half..]]
        .into_iter()
        .flat_map(|part| {
            let mut part_tallies = BatchTallies::new();
            for (rule_id, label_key, entry) in part {
                part_tallies
                    .by_rule
                    .get_or_insert_with(rule_id, InsertionMap::new)
                    .insert(label_key, (*entry).clone());
            }
            build_size_bounded_payloads(rules, &part_tallies, time_ms, max_bytes)
        })
        .collect()
}

#[derive(Default)]
struct EmissionState {
    aggregator: Option<MetricRulesWindowAggregator>,
    idle_timer: Option<JoinHandle<()>>,
    stopping: bool,
}

enum Serial {
    None,
    /// Waits for the idle flush lock before it sends.
    Wait,
    /// Holds the idle flush lock, and schedules the next idle flush when it ends.
    Held(OwnedMutexGuard<()>),
}

/// Ends the count of one delivery, also when it panics.
struct DeliveryDone(Arc<MetricRulesEmission>);

impl Drop for DeliveryDone {
    fn drop(&mut self) {
        self.0.deliveries.send_modify(|n| *n -= 1);
    }
}

/// `MetricRulesEmission`. A window closes at the end of the next batch, or on the idle timer, and keeps its start timestamp.
pub struct MetricRulesEmission {
    emitter: Option<Arc<dyn MetricsEmitter>>,
    is_windowed_team: Box<dyn Fn(i64) -> bool + Send + Sync>,
    clock: Clock,
    max_request_bytes: usize,
    state: Mutex<EmissionState>,
    /// Held by the idle flush while it sends, so one runs at a time and a revoke or shutdown waits for it.
    idle_flush: Arc<tokio::sync::Mutex<()>>,
    /// Closed windows still sending. Each delivery owns its window, so a cancelled caller loses no counts.
    deliveries: watch::Sender<usize>,
    this: Weak<MetricRulesEmission>,
}

impl MetricRulesEmission {
    pub fn new(
        emitter: Option<Arc<dyn MetricsEmitter>>,
        is_windowed_team: impl Fn(i64) -> bool + Send + Sync + 'static,
        window_ms: f64,
        clock: Clock,
    ) -> Arc<Self> {
        Self::with_max_request_bytes(
            emitter,
            is_windowed_team,
            window_ms,
            clock,
            MAX_METRIC_RULES_REQUEST_BYTES,
        )
    }

    pub fn with_max_request_bytes(
        emitter: Option<Arc<dyn MetricsEmitter>>,
        is_windowed_team: impl Fn(i64) -> bool + Send + Sync + 'static,
        window_ms: f64,
        clock: Clock,
        max_request_bytes: usize,
    ) -> Arc<Self> {
        Arc::new_cyclic(|this| Self {
            emitter,
            is_windowed_team: Box::new(is_windowed_team),
            clock,
            max_request_bytes,
            state: Mutex::new(EmissionState {
                aggregator: Some(MetricRulesWindowAggregator::new(window_ms)),
                ..Default::default()
            }),
            idle_flush: Arc::new(tokio::sync::Mutex::new(())),
            deliveries: watch::Sender::new(0),
            this: this.clone(),
        })
    }

    /// Call `deliver` inside `f`, so `flush_all` sees a delivery as soon as its window is taken.
    fn with_aggregator<T>(&self, f: impl FnOnce(&mut MetricRulesWindowAggregator) -> T) -> T {
        let mut state = self.state.lock().unwrap();
        f(state
            .aggregator
            .as_mut()
            .expect("the aggregator is always set"))
    }

    pub async fn emit_batch(&self, by_team: Vec<(i64, MetricRuleTeamTallies)>) {
        let now_ms = (self.clock)();
        let started = tokio::time::Instant::now();
        // The closed window is taken before the adds, so this batch's counts open the next window. One lock covers all adds.
        let (delivery, per_batch) = self.with_aggregator(|aggregator| {
            let delivery = self.deliver(aggregator.take_closed(now_ms), Serial::None);
            let mut per_batch = Vec::new();
            for (team_id, batch) in by_team {
                if (self.is_windowed_team)(team_id) {
                    aggregator.add(team_id, &batch, now_ms);
                } else {
                    per_batch.push((team_id, batch));
                }
            }
            (delivery, per_batch)
        });
        for (team_id, batch) in &per_batch {
            self.send(*team_id, batch, now_ms).await;
        }
        // The other teams' exports took time, and the timer must still fire when the window ends.
        self.schedule_idle_flush(now_ms + started.elapsed().as_secs_f64() * 1000.0);
        if let Some(delivery) = delivery {
            let _ = delivery.await;
        }
    }

    /// Sends the open window on shutdown, stops the idle timer for good, and waits for every delivery.
    pub async fn flush_all(&self) {
        self.state.lock().unwrap().stopping = true;
        self.flush_open();
        let _ = self.deliveries.subscribe().wait_for(|n| *n == 0).await;
    }

    /// Takes the open window, as on a revoke, and sends it in the background. Later batches open a new window.
    pub fn flush_open(&self) -> Option<JoinHandle<()>> {
        self.clear_idle_timer();
        self.with_aggregator(|a| self.deliver(a.take_all(), Serial::Wait))
    }

    fn deliver(
        &self,
        flushes: Vec<MetricRuleWindowFlush>,
        serial: Serial,
    ) -> Option<JoinHandle<()>> {
        if flushes.is_empty() {
            return None;
        }
        let this = self.this.upgrade()?;
        self.deliveries.send_modify(|n| *n += 1);
        Some(tokio::spawn(async move {
            let _done = DeliveryDone(this.clone());
            let (guard, reschedule) = match serial {
                Serial::None => (None, false),
                Serial::Wait => (Some(this.idle_flush.clone().lock_owned().await), false),
                Serial::Held(guard) => (Some(guard), true),
            };
            this.send_flushes(flushes).await;
            drop(guard);
            if reschedule {
                this.schedule_idle_flush((this.clock)());
            }
        }))
    }

    fn clear_idle_timer(&self) {
        if let Some(timer) = self.state.lock().unwrap().idle_timer.take() {
            timer.abort();
        }
    }

    fn schedule_idle_flush(&self, now_ms: f64) {
        let mut state = self.state.lock().unwrap();
        if let Some(timer) = state.idle_timer.take() {
            timer.abort();
        }
        let closes_at = state.aggregator.as_ref().and_then(|a| a.closes_at_ms());
        let (Some(closes_at), false) = (closes_at, state.stopping) else {
            return;
        };
        let delay = Duration::from_secs_f64(((closes_at - now_ms).max(0.0)) / 1000.0);
        let this = self.this.clone();
        state.idle_timer = Some(tokio::spawn(async move {
            tokio::time::sleep(delay).await;
            let Some(emission) = this.upgrade() else {
                return;
            };
            // A flush still sending reschedules when it ends, so a slow endpoint cannot pile up windows.
            let Ok(guard) = emission.idle_flush.clone().try_lock_owned() else {
                return;
            };
            let now_ms = (emission.clock)();
            emission
                .with_aggregator(|a| emission.deliver(a.take_closed(now_ms), Serial::Held(guard)));
            emission.schedule_idle_flush(now_ms);
        }));
    }

    async fn send_flushes(&self, flushes: Vec<MetricRuleWindowFlush>) {
        for flush in flushes {
            self.send(flush.team_id, &flush.batch, flush.window_start_ms)
                .await;
        }
    }

    async fn send(&self, team_id: i64, batch: &MetricRuleTeamTallies, time_ms: f64) {
        let Some(emitter) = &self.emitter else {
            return;
        };
        for payload in build_size_bounded_payloads(
            &batch.rules,
            &batch.tallies,
            time_ms,
            self.max_request_bytes,
        ) {
            emitter.emit(&batch.token, team_id, &payload).await;
        }
    }
}

impl Drop for MetricRulesEmission {
    fn drop(&mut self) {
        if let Some(timer) = self.state.get_mut().ok().and_then(|s| s.idle_timer.take()) {
            timer.abort();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::js::{json_parse, JsString};
    use crate::metric_rules::{compile_metric_rules, LabelValue, MetricRuleRow};
    use async_trait::async_trait;

    const WINDOW_START_MS: f64 = 1_700_000_040_000.0;
    const TEAM: i64 = 2;
    const OTHER_TEAM: i64 = 3;

    fn rule(value_attribute: Option<&str>) -> CompiledMetricRule {
        let value = value_attribute.map_or("null".to_string(), |v| format!("\"{v}\""));
        let row = json_parse(&format!(
            r#"{{"id":"rule-1","metric_name":"log.requests","filter_group":null,"value_attribute":{value},"group_by":["attributes.route"],"source":"logs"}}"#
        ))
        .unwrap();
        let JsValue::Object(row) = row else { panic!() };
        compile_metric_rules(&[MetricRuleRow::from_js(&row)])
            .unwrap()
            .remove(0)
    }

    /// `values` are the measured values of each record, one label set per route.
    fn batch(rule: &CompiledMetricRule, routes: &[(&str, &[f64])]) -> MetricRuleTeamTallies {
        let histogram = rule.value_attribute.is_some();
        let mut tallies = BatchTallies::new();
        let by_label = tallies
            .by_rule
            .get_or_insert_with(&rule.id, InsertionMap::new);
        for (route, values) in routes {
            let mut buckets = vec![0u64; 16];
            for v in *values {
                let i = crate::metric_rules::DEFAULT_HISTOGRAM_BOUNDS
                    .iter()
                    .position(|b| v <= b)
                    .unwrap_or(15);
                buckets[i] += 1;
            }
            by_label.insert(
                &format!("[\"{route}\"]"),
                MetricTallyEntry {
                    label_values: vec![LabelValue::String(JsString::from(*route))],
                    count: values.len() as u64,
                    sum: if histogram {
                        values.iter().sum()
                    } else {
                        values.len() as f64
                    },
                    bucket_counts: histogram.then_some(buckets),
                    overflow: false,
                    exemplar_trace_id: None,
                    exemplar_span_id: None,
                },
            );
        }
        MetricRuleTeamTallies {
            token: "phc_test".to_string(),
            rules: vec![rule.clone()],
            tallies,
        }
    }

    fn ones(n: usize) -> Vec<f64> {
        vec![1.0; n]
    }

    type Sent = Arc<Mutex<Vec<(i64, JsValue)>>>;

    struct Recorder {
        sent: Sent,
        gate: tokio::sync::watch::Receiver<bool>,
        in_flight: Mutex<(u32, u32)>,
    }

    #[async_trait]
    impl MetricsEmitter for Recorder {
        async fn emit(&self, _token: &str, team_id: i64, payload: &JsValue) -> bool {
            {
                let mut f = self.in_flight.lock().unwrap();
                f.0 += 1;
                f.1 = f.1.max(f.0);
            }
            let _ = self.gate.clone().wait_for(|open| *open).await;
            self.in_flight.lock().unwrap().0 -= 1;
            self.sent.lock().unwrap().push((team_id, payload.clone()));
            true
        }
    }

    struct Setup {
        emission: Arc<MetricRulesEmission>,
        sent: Sent,
        gate: tokio::sync::watch::Sender<bool>,
        recorder: Arc<Recorder>,
    }

    /// The clock follows tokio's paused time from `WINDOW_START_MS`.
    fn setup(windowed: &'static [i64], open: bool) -> Setup {
        let sent: Sent = Default::default();
        let (gate, rx) = tokio::sync::watch::channel(open);
        let recorder = Arc::new(Recorder {
            sent: sent.clone(),
            gate: rx,
            in_flight: Mutex::new((0, 0)),
        });
        let base = tokio::time::Instant::now();
        let emission = MetricRulesEmission::new(
            Some(recorder.clone()),
            move |team| windowed.contains(&team),
            60_000.0,
            Arc::new(move || WINDOW_START_MS + base.elapsed().as_secs_f64() * 1000.0),
        );
        Setup {
            emission,
            sent,
            gate,
            recorder,
        }
    }

    fn get<'a>(v: &'a JsValue, key: &str) -> &'a JsValue {
        let JsValue::Object(o) = v else {
            panic!("{v:?}")
        };
        o.get(key).unwrap_or(&JsValue::Null)
    }

    fn items(v: &JsValue) -> &[JsValue] {
        match v {
            JsValue::Array(a) => a,
            _ => &[],
        }
    }

    fn num(v: &JsValue) -> f64 {
        match v {
            JsValue::Number(n) => *n,
            _ => f64::NAN,
        }
    }

    /// (team, route, time ms, asDouble or count) of every data point.
    fn points(sent: &Sent) -> Vec<(i64, String, f64, f64)> {
        let mut out = Vec::new();
        for (team, payload) in sent.lock().unwrap().iter() {
            for rm in items(get(payload, "resourceMetrics")) {
                for sm in items(get(rm, "scopeMetrics")) {
                    for m in items(get(sm, "metrics")) {
                        let histogram = !matches!(get(m, "histogram"), JsValue::Null);
                        let data = if histogram {
                            get(m, "histogram")
                        } else {
                            get(m, "sum")
                        };
                        for dp in items(get(data, "dataPoints")) {
                            let route = items(get(dp, "attributes"))
                                .iter()
                                .find(|a| matches!(get(a, "key"), JsValue::String(k) if *k == "route"))
                                .map(|a| match get(get(a, "value"), "stringValue") {
                                    JsValue::String(s) => s.to_utf8_lossy().into_owned(),
                                    _ => String::new(),
                                })
                                .unwrap_or_default();
                            let JsValue::String(time) = get(dp, "timeUnixNano") else {
                                panic!()
                            };
                            let time_ms =
                                (time.to_utf8_lossy().parse::<i128>().unwrap() / 1_000_000) as f64;
                            let value = if histogram {
                                num(get(dp, "count"))
                            } else {
                                num(get(dp, "asDouble"))
                            };
                            out.push((*team, route, time_ms, value));
                        }
                    }
                }
            }
        }
        out
    }

    async fn advance(ms: u64) {
        tokio::time::sleep(Duration::from_millis(ms)).await;
        for _ in 0..20 {
            tokio::task::yield_now().await;
        }
    }

    #[tokio::test(start_paused = true)]
    async fn sends_one_point_per_series_per_window_with_the_summed_count() {
        let s = setup(&[TEAM], true);
        let r = rule(None);
        for n in [5, 7, 11] {
            s.emission
                .emit_batch(vec![(TEAM, batch(&r, &[("/a", &ones(n))]))])
                .await;
            advance(1).await;
        }
        assert!(s.sent.lock().unwrap().is_empty());
        advance(60_000).await;
        assert_eq!(
            points(&s.sent),
            vec![(TEAM, "/a".to_string(), WINDOW_START_MS, 23.0)]
        );
    }

    #[tokio::test(start_paused = true)]
    async fn keeps_label_sets_and_teams_apart_and_sends_others_per_batch() {
        let s = setup(&[TEAM, OTHER_TEAM], true);
        let r = rule(None);
        s.emission
            .emit_batch(vec![
                (TEAM, batch(&r, &[("/a", &ones(2)), ("/b", &ones(3))])),
                (OTHER_TEAM, batch(&r, &[("/a", &ones(1))])),
                (4, batch(&r, &[("/a", &ones(1))])),
            ])
            .await;
        s.emission
            .emit_batch(vec![
                (TEAM, batch(&r, &[("/a", &ones(1))])),
                (4, batch(&r, &[("/a", &ones(1))])),
            ])
            .await;
        s.emission.flush_all().await;
        let mut got = points(&s.sent);
        got.sort_by(|a, b| a.partial_cmp(b).unwrap());
        assert_eq!(
            got,
            vec![
                (TEAM, "/a".to_string(), WINDOW_START_MS, 3.0),
                (TEAM, "/b".to_string(), WINDOW_START_MS, 3.0),
                (OTHER_TEAM, "/a".to_string(), WINDOW_START_MS, 1.0),
                (4, "/a".to_string(), WINDOW_START_MS, 1.0),
                (4, "/a".to_string(), WINDOW_START_MS, 1.0),
            ]
        );
    }

    #[tokio::test(start_paused = true)]
    async fn adds_histogram_buckets_and_keeps_an_edited_rule_apart() {
        let s = setup(&[TEAM], true);
        let histogram = rule(Some("attributes.duration_ms"));
        s.emission
            .emit_batch(vec![(TEAM, batch(&histogram, &[("/a", &[3.0])]))])
            .await;
        s.emission
            .emit_batch(vec![(TEAM, batch(&histogram, &[("/a", &[3.0, 400.0])]))])
            .await;
        s.emission
            .emit_batch(vec![(TEAM, batch(&rule(None), &[("/a", &ones(1))]))])
            .await;
        s.emission.flush_all().await;

        let sent = s.sent.lock().unwrap().clone();
        assert_eq!(sent.len(), 1);
        let metrics = items(get(
            &items(get(
                &items(get(&sent[0].1, "resourceMetrics"))[0],
                "scopeMetrics",
            ))[0],
            "metrics",
        ))
        .to_vec();
        assert_eq!(metrics.len(), 2);
        let dp = &items(get(get(&metrics[0], "histogram"), "dataPoints"))[0];
        assert_eq!(num(get(dp, "count")), 3.0);
        assert_eq!(num(get(dp, "sum")), 406.0);
        let buckets: Vec<f64> = items(get(dp, "bucketCounts")).iter().map(num).collect();
        assert_eq!(
            (buckets[1], buckets[8], buckets.iter().sum::<f64>()),
            (2.0, 1.0, 3.0)
        );
        let counter = &items(get(get(&metrics[1], "sum"), "dataPoints"))[0];
        assert_eq!(num(get(counter, "asDouble")), 1.0);
    }

    #[tokio::test(start_paused = true)]
    async fn the_idle_timer_sends_an_expired_window_and_survives_a_revoke_flush() {
        let s = setup(&[TEAM], true);
        let r = rule(None);
        s.emission
            .emit_batch(vec![(TEAM, batch(&r, &[("/a", &ones(1))]))])
            .await;
        s.emission.flush_open().unwrap().await.unwrap();
        assert_eq!(
            points(&s.sent),
            vec![(TEAM, "/a".to_string(), WINDOW_START_MS, 1.0)]
        );
        s.sent.lock().unwrap().clear();

        s.emission
            .emit_batch(vec![(TEAM, batch(&r, &[("/a", &ones(2))]))])
            .await;
        advance(59_999).await;
        assert!(s.sent.lock().unwrap().is_empty());
        advance(1).await;
        assert_eq!(
            points(&s.sent),
            vec![(TEAM, "/a".to_string(), WINDOW_START_MS, 2.0)]
        );
    }

    #[tokio::test(start_paused = true)]
    async fn runs_one_idle_flush_at_a_time_and_shutdown_waits_for_it() {
        let s = setup(&[TEAM], false);
        let r = rule(None);
        s.emission
            .emit_batch(vec![(TEAM, batch(&r, &[("/a", &ones(1))]))])
            .await;
        advance(60_000).await;
        s.emission
            .emit_batch(vec![(TEAM, batch(&r, &[("/a", &ones(1))]))])
            .await;
        advance(60_000).await;
        assert_eq!(s.recorder.in_flight.lock().unwrap().1, 1);

        let emission = s.emission.clone();
        let stopping = tokio::spawn(async move { emission.flush_all().await });
        advance(0).await;
        assert!(!stopping.is_finished());
        s.gate.send(true).unwrap();
        stopping.await.unwrap();
        let times: Vec<f64> = points(&s.sent).iter().map(|p| p.2).collect();
        assert_eq!(times, vec![WINDOW_START_MS, WINDOW_START_MS + 60_000.0]);
        assert_eq!(s.recorder.in_flight.lock().unwrap().1, 1);
    }

    #[tokio::test(start_paused = true)]
    async fn a_cancelled_batch_still_sends_the_window_it_closed() {
        let s = setup(&[TEAM], false);
        let r = rule(None);
        s.emission
            .emit_batch(vec![(TEAM, batch(&r, &[("/a", &ones(1))]))])
            .await;
        // Keeps the idle timer off, so the next batch closes the window.
        let idle = s.emission.idle_flush.clone().try_lock_owned().unwrap();
        advance(60_000).await;
        let cancelled = tokio::time::timeout(
            Duration::from_millis(1),
            s.emission
                .emit_batch(vec![(TEAM, batch(&r, &[("/a", &ones(2))]))]),
        )
        .await;
        assert!(cancelled.is_err());
        drop(idle);

        let revoke = s.emission.flush_open().unwrap();
        advance(0).await;
        assert!(!revoke.is_finished());
        s.gate.send(true).unwrap();
        s.emission.flush_all().await;
        let mut got = points(&s.sent);
        got.sort_by(|a, b| a.partial_cmp(b).unwrap());
        assert_eq!(
            got,
            vec![
                (TEAM, "/a".to_string(), WINDOW_START_MS, 1.0),
                (TEAM, "/a".to_string(), WINDOW_START_MS + 60_000.0, 2.0),
            ]
        );
    }

    #[test]
    fn splits_a_payload_too_large_for_one_request() {
        let r = rule(None);
        let routes: Vec<String> = (0..40).map(|i| format!("/route-{i}")).collect();
        let one = ones(1);
        let pairs: Vec<(&str, &[f64])> = routes.iter().map(|r| (r.as_str(), &one[..])).collect();
        let b = batch(&r, &pairs);

        let whole = build_size_bounded_payloads(&b.rules, &b.tallies, WINDOW_START_MS, usize::MAX);
        let expected = build_metric_rules_otlp_payload(&b.rules, &b.tallies, WINDOW_START_MS);
        assert_eq!(
            whole.iter().map(json_stringify).collect::<Vec<_>>(),
            expected.iter().map(json_stringify).collect::<Vec<_>>()
        );

        let parts = build_size_bounded_payloads(&b.rules, &b.tallies, WINDOW_START_MS, 2_000);
        assert!(parts.len() > 1);
        assert!(parts.iter().all(|p| json_stringify(p).len() <= 2_000));
        let sent: Sent = Arc::new(Mutex::new(parts.into_iter().map(|p| (TEAM, p)).collect()));
        let mut got: Vec<String> = points(&sent).into_iter().map(|p| p.1).collect();
        let mut want = routes.clone();
        got.sort();
        want.sort();
        assert_eq!(got, want);
    }

    #[test]
    fn normalizes_the_window_to_whole_steps() {
        for (input, expected) in [
            (60_000.0, 60_000.0),
            (15_000.0, 20_000.0),
            (1.0, 10_000.0),
            (0.0, 60_000.0),
            (f64::NAN, 60_000.0),
        ] {
            assert_eq!(normalize_metric_rules_window_ms(input), expected, "{input}");
        }
    }
}
