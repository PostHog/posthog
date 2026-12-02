//! A per-team count of the Postgres connections that a team's work holds, kept in each pod.
//!
//! Pods do not share the count, so a team whose events reach N pods can hold N times its limit
//! across the fleet. A slot is taken before the wait for a pool connection and is released with the
//! connection, so the count includes calls that wait for the pool.
//!
//! In `shadow` mode the count is only measured. A team whose count goes over its limit is marked hot
//! for a short window, and the events that arrive for it in that window are counted.
//!
//! In `enforce` mode, for requests that name their lane, a main-lane call over the limit is refused
//! and a hot team's main-lane events are given back before any work starts. An overflow-lane call
//! has nowhere else to send its event, so it waits, until `CYMBAL_TEAM_DB_SLOTS_OVERFLOW_WAIT_MS`
//! after its batch started. Keep that below the consumer's Cymbal timeout, or the consumer resends
//! each event of a timed-out request alone.

use std::{
    collections::{HashMap, HashSet},
    ops::{Deref, DerefMut},
    sync::{
        atomic::{AtomicUsize, Ordering},
        Arc, Mutex, MutexGuard,
    },
    time::{Duration, Instant},
};

use sqlx::{pool::PoolConnection, PgConnection, PgPool, Postgres};
use tokio::sync::{OwnedSemaphorePermit, Semaphore};
use tracing::warn;

use crate::{
    error::UnhandledError,
    metric_consts::{
        TEAM_DB_SLOTS_CALLS, TEAM_DB_SLOTS_HOT_EVENTS, TEAM_DB_SLOTS_IN_FLIGHT, TEAM_DB_SLOTS_TEAMS,
    },
    modes::processing::{
        batch_budget::{acquire_before, finish_before, now, shed_if_spent},
        config::{parse_shedding_mode, ProcessingConfig, SheddingMode},
        lane::Lane,
    },
    types::operator::TeamId,
};

pub const TEAM_BUSY: &str = "team_busy";
const WAIT_EXPIRED_MESSAGE: &str =
    "the team's database slots stayed busy for the whole overflow wait";

const SWEEP_INTERVAL: Duration = Duration::from_secs(1);
const WARN_INTERVAL: Duration = Duration::from_secs(60);
// Each labelled team keeps its metric series until the pod restarts, so the number of teams that
// get one is capped. Later hot teams share the `other` series.
const MAX_LABELLED_TEAMS: usize = 50;

pub struct TeamDbSlots {
    default_limit: usize,
    overrides: HashMap<TeamId, usize>,
    hot_window: Duration,
    overflow_wait: Duration,
    max_labelled_teams: usize,
    enforce: bool,
    state: Mutex<State>,
}

struct State {
    teams: HashMap<TeamId, TeamUsage>,
    last_sweep: Instant,
    labelled_teams: HashSet<TeamId>,
}

struct TeamUsage {
    slots: Arc<TeamSlots>,
    hot_until: Option<Instant>,
    quiet_until: Option<Instant>,
}

struct TeamSlots {
    in_flight: AtomicUsize,
    permits: Arc<Semaphore>,
}

impl TeamUsage {
    fn new(limit: usize) -> Self {
        Self {
            slots: Arc::new(TeamSlots {
                in_flight: AtomicUsize::new(0),
                permits: Arc::new(Semaphore::new(limit)),
            }),
            hot_until: None,
            quiet_until: None,
        }
    }
}

enum Begun {
    Taken(SlotGuard),
    Refused,
    Wait(Arc<TeamSlots>, Instant),
}

struct SlotGuard {
    slots: Arc<TeamSlots>,
    _permit: Option<OwnedSemaphorePermit>,
}

impl SlotGuard {
    fn take(slots: Arc<TeamSlots>, permit: Option<OwnedSemaphorePermit>) -> (Self, usize) {
        let in_flight = slots.in_flight.fetch_add(1, Ordering::Relaxed) + 1;
        let guard = Self {
            slots,
            _permit: permit,
        };
        (guard, in_flight)
    }
}

impl Drop for SlotGuard {
    fn drop(&mut self) {
        self.slots.in_flight.fetch_sub(1, Ordering::Relaxed);
    }
}

#[derive(Clone, Copy, Debug, Default)]
pub enum SlotAdmission {
    #[default]
    Uncapped,
    RefuseAtLimit,
    /// The call waits for a slot, and is shed if it is still waiting then.
    WaitUntil(Instant),
}

#[derive(Clone, Copy, Debug, Default)]
pub struct ConnectionLimits {
    /// An enforcing main-lane budget's deadline. A call that has no connection by then is shed.
    pub deadline: Option<Instant>,
    pub admission: SlotAdmission,
}

/// A pooled connection that holds one of its team's slots until it goes back to the pool.
pub struct TeamConnection {
    conn: PoolConnection<Postgres>,
    _slot: Option<SlotGuard>,
}

impl Deref for TeamConnection {
    type Target = PgConnection;

    fn deref(&self) -> &PgConnection {
        &self.conn
    }
}

impl DerefMut for TeamConnection {
    fn deref_mut(&mut self) -> &mut PgConnection {
        &mut self.conn
    }
}

/// Checks out a pool connection that holds a team slot. With `slots` off, it is a plain checkout.
pub async fn acquire_connection(
    slots: Option<&TeamDbSlots>,
    pool: &PgPool,
    team_id: TeamId,
    limits: ConnectionLimits,
) -> Result<TeamConnection, UnhandledError> {
    // An event shed at the deadline must not take a slot or mark its team hot on the way out.
    shed_if_spent(limits.deadline)?;
    let slot = match slots {
        Some(slots) => Some(slots.acquire(team_id, limits.admission).await?),
        None => None,
    };
    let conn = acquire_before(limits.deadline, pool.acquire()).await?;
    Ok(TeamConnection { conn, _slot: slot })
}

impl TeamDbSlots {
    pub fn from_config(config: &ProcessingConfig) -> Result<Option<Arc<Self>>, UnhandledError> {
        let Some(mode) =
            parse_shedding_mode("CYMBAL_TEAM_DB_SLOTS_MODE", &config.team_db_slots_mode)?
        else {
            return Ok(None);
        };
        if config.team_db_slots == 0 {
            return Err(UnhandledError::Other(
                "CYMBAL_TEAM_DB_SLOTS must be at least 1".to_string(),
            ));
        }
        if config.team_db_slots_overflow_wait_ms == 0 {
            return Err(UnhandledError::Other(
                "CYMBAL_TEAM_DB_SLOTS_OVERFLOW_WAIT_MS must be at least 1".to_string(),
            ));
        }
        let overrides = parse_overrides(&config.team_db_slots_overrides)?;
        Ok(Some(Arc::new(Self::new(
            config.team_db_slots,
            overrides,
            Duration::from_secs(config.team_hot_window_secs),
            Duration::from_millis(config.team_db_slots_overflow_wait_ms),
            mode == SheddingMode::Enforce,
        ))))
    }

    fn new(
        default_limit: usize,
        overrides: HashMap<TeamId, usize>,
        hot_window: Duration,
        overflow_wait: Duration,
        enforce: bool,
    ) -> Self {
        Self {
            default_limit,
            overrides,
            hot_window,
            overflow_wait,
            max_labelled_teams: MAX_LABELLED_TEAMS,
            enforce,
            state: Mutex::new(State {
                teams: HashMap::new(),
                last_sweep: Instant::now(),
                labelled_teams: HashSet::new(),
            }),
        }
    }

    /// Call it once per batch, because the overflow wait counts from the batch start.
    pub fn admission(&self, lane: Option<Lane>) -> SlotAdmission {
        match (self.enforce, lane) {
            (true, Some(Lane::Main)) => SlotAdmission::RefuseAtLimit,
            (true, Some(Lane::Overflow)) => SlotAdmission::WaitUntil(now() + self.overflow_wait),
            _ => SlotAdmission::Uncapped,
        }
    }

    pub fn is_hot(&self, team_id: TeamId) -> bool {
        self.is_hot_at(team_id, Instant::now())
    }

    /// Shedding a hot team before any work starts keeps its resolution work off the main lane too.
    pub fn sheds_hot_teams(&self, lane: Option<Lane>) -> bool {
        matches!(self.admission(lane), SlotAdmission::RefuseAtLimit)
    }

    pub fn record_hot_arrivals(
        &self,
        team_ids: impl IntoIterator<Item = TeamId>,
    ) -> HashSet<TeamId> {
        let hot = self.hot_arrivals_at(team_ids, Instant::now());
        for (_, label, events) in &hot {
            let team: Arc<str> = match label {
                Some(team_id) => Arc::from(team_id.to_string()),
                None => Arc::from("other"),
            };
            metrics::counter!(TEAM_DB_SLOTS_HOT_EVENTS, "team_id" => team).increment(*events);
        }
        hot.into_iter().map(|(team_id, _, _)| team_id).collect()
    }

    async fn acquire(
        &self,
        team_id: TeamId,
        admission: SlotAdmission,
    ) -> Result<SlotGuard, UnhandledError> {
        match self.begin_at(team_id, admission, Instant::now()) {
            Begun::Taken(guard) => Ok(guard),
            Begun::Refused => Err(UnhandledError::Shed {
                code: TEAM_BUSY,
                message: "the team is at its database slot limit",
            }),
            Begun::Wait(slots, deadline) => {
                let waited = finish_before(deadline, slots.permits.clone().acquire_owned()).await;
                let outcome = if waited.is_some() {
                    "waited"
                } else {
                    "wait_expired"
                };
                metrics::counter!(TEAM_DB_SLOTS_CALLS, "outcome" => outcome).increment(1);
                let permit = waited
                    .ok_or(UnhandledError::Shed {
                        code: TEAM_BUSY,
                        message: WAIT_EXPIRED_MESSAGE,
                    })?
                    .map_err(|_| {
                        UnhandledError::Other("team db slot semaphore closed".to_string())
                    })?;
                let (guard, in_flight) = SlotGuard::take(slots, Some(permit));
                metrics::histogram!(TEAM_DB_SLOTS_IN_FLIGHT).record(in_flight as f64);
                Ok(guard)
            }
        }
    }

    fn begin_at(&self, team_id: TeamId, admission: SlotAdmission, now: Instant) -> Begun {
        let limit = self.limit(team_id);
        let mut state = self.lock(now);
        let usage = state
            .teams
            .entry(team_id)
            .or_insert_with(|| TeamUsage::new(limit));
        let slots = usage.slots.clone();
        let permit = match admission {
            SlotAdmission::Uncapped => None,
            SlotAdmission::RefuseAtLimit | SlotAdmission::WaitUntil(_) => {
                Some(slots.permits.clone().try_acquire_owned())
            }
        };
        let (begun, in_flight) = match (admission, permit) {
            (SlotAdmission::RefuseAtLimit, Some(Err(_))) => {
                (Begun::Refused, slots.in_flight.load(Ordering::Relaxed))
            }
            (SlotAdmission::WaitUntil(deadline), Some(Err(_))) => {
                let in_flight = slots.in_flight.load(Ordering::Relaxed);
                (Begun::Wait(slots, deadline), in_flight)
            }
            (_, permit) => {
                let (guard, in_flight) = SlotGuard::take(slots, permit.and_then(Result::ok));
                (Begun::Taken(guard), in_flight)
            }
        };
        let over_limit = !matches!(begun, Begun::Taken(_)) || in_flight > limit;
        let warn_now = over_limit && usage.quiet_until.is_none_or(|quiet| now >= quiet);
        if over_limit {
            usage.hot_until = usage.hot_until.max(Some(now + self.hot_window));
        }
        if warn_now {
            usage.quiet_until = Some(now + WARN_INTERVAL);
        }
        drop(state);

        // A wait is counted when it ends, as `waited` or `wait_expired`.
        let outcome = match &begun {
            Begun::Refused => Some("refused"),
            Begun::Wait(..) => None,
            Begun::Taken(_) if over_limit => Some("over_limit"),
            Begun::Taken(_) => Some("within"),
        };
        if let Begun::Taken(_) = begun {
            metrics::histogram!(TEAM_DB_SLOTS_IN_FLIGHT).record(in_flight as f64);
        }
        if let Some(outcome) = outcome {
            metrics::counter!(TEAM_DB_SLOTS_CALLS, "outcome" => outcome).increment(1);
        }
        if warn_now {
            warn!(
                team_id,
                in_flight, limit, "Team is over its database slot limit"
            );
        }
        begun
    }

    fn is_hot_at(&self, team_id: TeamId, now: Instant) -> bool {
        self.lock(now).is_hot(team_id, now)
    }

    fn hot_arrivals_at(
        &self,
        team_ids: impl IntoIterator<Item = TeamId>,
        now: Instant,
    ) -> Vec<(TeamId, Option<TeamId>, u64)> {
        let mut events_per_team: HashMap<TeamId, u64> = HashMap::new();
        for team_id in team_ids {
            *events_per_team.entry(team_id).or_default() += 1;
        }
        let mut state = self.lock(now);
        let hot: Vec<(TeamId, u64)> = events_per_team
            .into_iter()
            .filter(|(team_id, _)| state.is_hot(*team_id, now))
            .collect();
        hot.into_iter()
            .map(|(team_id, events)| {
                let label = state.label(team_id, self.max_labelled_teams);
                (team_id, label, events)
            })
            .collect()
    }

    fn lock(&self, now: Instant) -> MutexGuard<'_, State> {
        let mut state = self.state.lock().expect("team db slots mutex poisoned");
        if now.saturating_duration_since(state.last_sweep) >= SWEEP_INTERVAL {
            // Each guard and waiter clones its team's slots, so a sole owner means nothing is in
            // flight. Dropping held slots would start a second count and permit set for the team.
            state.teams.retain(|_, usage| {
                Arc::strong_count(&usage.slots) > 1
                    || usage.hot_until.is_some_and(|until| until > now)
                    || usage.quiet_until.is_some_and(|until| until > now)
            });
            state.last_sweep = now;
            metrics::gauge!(TEAM_DB_SLOTS_TEAMS).set(state.teams.len() as f64);
        }
        state
    }

    fn limit(&self, team_id: TeamId) -> usize {
        self.overrides
            .get(&team_id)
            .copied()
            .unwrap_or(self.default_limit)
    }
}

impl State {
    fn label(&mut self, team_id: TeamId, max_labelled_teams: usize) -> Option<TeamId> {
        if self.labelled_teams.contains(&team_id) || self.labelled_teams.len() < max_labelled_teams
        {
            self.labelled_teams.insert(team_id);
            Some(team_id)
        } else {
            None
        }
    }

    fn is_hot(&self, team_id: TeamId, now: Instant) -> bool {
        self.teams
            .get(&team_id)
            .and_then(|usage| usage.hot_until)
            .is_some_and(|until| until > now)
    }
}

/// Parses `team:limit` pairs. A typo must stop startup, because a skipped entry would silently
/// give that team the default limit.
fn parse_overrides(value: &str) -> Result<HashMap<TeamId, usize>, UnhandledError> {
    let mut overrides = HashMap::new();
    for entry in value.split(',').map(str::trim).filter(|e| !e.is_empty()) {
        let invalid = || {
            UnhandledError::Other(format!(
                "invalid entry {entry:?} in CYMBAL_TEAM_DB_SLOTS_OVERRIDES (expected team:limit, limit at least 1)"
            ))
        };
        let (team, limit) = entry.split_once(':').ok_or_else(invalid)?;
        let team: TeamId = team.trim().parse().map_err(|_| invalid())?;
        let limit: usize = limit.trim().parse().map_err(|_| invalid())?;
        if limit == 0 || overrides.insert(team, limit).is_some() {
            return Err(invalid());
        }
    }
    Ok(overrides)
}

#[cfg(test)]
mod tests {
    use futures::FutureExt;

    use super::*;

    const WINDOW: Duration = Duration::from_secs(10);
    const OVERFLOW_WAIT: Duration = Duration::from_secs(30);

    fn slots(default_limit: usize, overrides: &[(TeamId, usize)]) -> TeamDbSlots {
        TeamDbSlots::new(
            default_limit,
            overrides.iter().copied().collect(),
            WINDOW,
            OVERFLOW_WAIT,
            false,
        )
    }

    fn enforcing(default_limit: usize) -> TeamDbSlots {
        TeamDbSlots::new(default_limit, HashMap::new(), WINDOW, OVERFLOW_WAIT, true)
    }

    impl TeamDbSlots {
        fn acquire_at(&self, team_id: TeamId, now: Instant) -> SlotGuard {
            match self.begin_at(team_id, SlotAdmission::Uncapped, now) {
                Begun::Taken(guard) => guard,
                Begun::Refused | Begun::Wait(..) => {
                    unreachable!("a call without a cap never finds the team full")
                }
            }
        }
    }

    #[tokio::test]
    async fn an_enforcing_main_lane_call_over_the_limit_is_refused_and_sheds_the_team() {
        let slots = enforcing(1);
        let main = slots.admission(Some(Lane::Main));
        let held = slots.acquire(1, main).await.unwrap();

        let refused = slots.acquire(1, main).await;

        assert!(
            matches!(
                refused,
                Err(UnhandledError::Shed {
                    code: TEAM_BUSY,
                    ..
                })
            ),
            "a main-lane call over the limit was not refused"
        );
        assert!(slots.is_hot(1));
        assert!(slots.sheds_hot_teams(Some(Lane::Main)));
        assert!(
            !slots.sheds_hot_teams(Some(Lane::Overflow)),
            "the overflow lane sheds a hot team's events"
        );
        drop(held);
        assert!(
            slots.acquire(1, main).await.is_ok(),
            "a released slot was not given to the next call"
        );
    }

    #[tokio::test(start_paused = true)]
    async fn an_enforcing_overflow_call_over_the_limit_waits_for_a_slot_until_its_deadline() {
        let slots = enforcing(1);
        let overflow = Some(Lane::Overflow);
        let held = slots.acquire(1, slots.admission(overflow)).await.unwrap();

        let mut waiting = Box::pin(slots.acquire(1, slots.admission(overflow)));
        assert!(
            futures::poll!(&mut waiting).is_pending(),
            "an overflow call over the limit did not wait"
        );
        assert!(slots.acquire(2, slots.admission(overflow)).await.is_ok());

        drop(held);
        let held = waiting.await.unwrap();

        let mut expiring = Box::pin(slots.acquire(1, slots.admission(overflow)));
        tokio::time::advance(OVERFLOW_WAIT - Duration::from_millis(1)).await;
        assert!(
            futures::poll!(&mut expiring).is_pending(),
            "an overflow call was shed before its deadline"
        );
        let expired = tokio::time::timeout(OVERFLOW_WAIT, expiring)
            .await
            .expect("an overflow call waited past its deadline");
        assert!(
            matches!(
                expired,
                Err(UnhandledError::Shed {
                    code: TEAM_BUSY,
                    ..
                })
            ),
            "an overflow call still waiting at its deadline was not shed"
        );
        drop(held);
    }

    #[tokio::test]
    async fn calls_without_an_enforced_lane_go_over_the_limit() {
        for (slots, lane) in [
            (enforcing(1), None),
            (slots(1, &[]), Some(Lane::Main)),
            (slots(1, &[]), Some(Lane::Overflow)),
        ] {
            let _first = slots.acquire(1, slots.admission(lane)).await.unwrap();
            let second = slots.acquire(1, slots.admission(lane)).now_or_never();

            assert!(
                matches!(second, Some(Ok(_))),
                "a call with lane {lane:?} was refused or waited"
            );
            assert!(slots.is_hot(1), "a call over the limit did not count");
            assert!(!slots.sheds_hot_teams(lane));
        }
    }

    #[test]
    fn a_team_turns_hot_only_when_its_own_calls_exceed_its_limit() {
        let slots = slots(2, &[(3, 4)]);
        let now = Instant::now();

        let first = slots.acquire_at(1, now);
        drop(slots.acquire_at(1, now));
        let _second = slots.acquire_at(1, now);
        let _other_team = slots.acquire_at(2, now);
        assert!(!slots.is_hot_at(1, now), "a released slot still counted");

        let _third = slots.acquire_at(1, now);
        assert!(slots.is_hot_at(1, now));
        assert!(
            !slots.is_hot_at(2, now),
            "one team's calls counted for another"
        );

        let _overridden: Vec<_> = (0..4).map(|_| slots.acquire_at(3, now)).collect();
        assert!(
            !slots.is_hot_at(3, now),
            "the override limit was not applied"
        );
        drop(first);
    }

    #[test]
    fn a_hot_team_cools_down_after_the_window() {
        let slots = slots(1, &[]);
        let now = Instant::now();
        {
            let _a = slots.acquire_at(1, now);
            let _b = slots.acquire_at(1, now);
        }

        assert!(slots.is_hot_at(1, now + WINDOW - Duration::from_millis(1)));
        assert!(!slots.is_hot_at(1, now + WINDOW));
    }

    #[test]
    fn hot_arrivals_count_the_events_of_hot_teams_only() {
        let slots = slots(1, &[]);
        let now = Instant::now();
        {
            let _a = slots.acquire_at(1, now);
            let _b = slots.acquire_at(1, now);
        }

        assert_eq!(slots.hot_arrivals_at([1, 2, 1], now), vec![(1, Some(1), 2)]);
    }

    #[test]
    fn hot_teams_past_the_label_cap_share_one_series() {
        let mut slots = slots(1, &[]);
        slots.max_labelled_teams = 1;
        let now = Instant::now();
        for team_id in [1, 2] {
            let _a = slots.acquire_at(team_id, now);
            let _b = slots.acquire_at(team_id, now);
        }

        assert_eq!(slots.hot_arrivals_at([1], now), vec![(1, Some(1), 1)]);
        assert_eq!(
            slots.hot_arrivals_at([2], now),
            vec![(2, None, 1)],
            "a team past the cap got its own series"
        );
        assert_eq!(
            slots.hot_arrivals_at([1], now),
            vec![(1, Some(1), 1)],
            "a labelled team lost its series"
        );
    }

    #[test]
    fn the_sweep_keeps_held_and_hot_teams_and_drops_idle_ones() {
        let slots = slots(1, &[]);
        let now = Instant::now();
        let held = slots.acquire_at(1, now);
        {
            let _a = slots.acquire_at(2, now);
            let _b = slots.acquire_at(2, now);
        }
        drop(slots.acquire_at(3, now));

        let later = now + SWEEP_INTERVAL;
        let _second = slots.acquire_at(1, later);

        assert!(
            slots.is_hot_at(1, later),
            "the sweep dropped a held slot, so the team's count restarted"
        );
        let teams = slots.state.lock().unwrap().teams.len();
        assert_eq!(teams, 2, "expected only the held team 1 and the hot team 2");
        drop(held);
    }

    #[test]
    fn overrides_parse_strictly() {
        assert_eq!(
            parse_overrides(" 1:5, 2:3 ,").unwrap(),
            HashMap::from([(1, 5), (2, 3)])
        );
        for bad in ["1", "x:1", "1:x", "1:0", "1:2,1:3"] {
            assert!(parse_overrides(bad).is_err(), "{bad:?} was accepted");
        }
    }
}
