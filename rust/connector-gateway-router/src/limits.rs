//! A cap on the calls one team has in flight on this router replica.
//!
//! The cap is set for the whole region (`TEAM_CONCURRENCY_CAP`) and divided
//! by the router replica count (`ROUTER_REPLICAS`), because each replica
//! counts only its own calls. Callers spread over the replicas, so the sum
//! stays near the regional cap.

use std::collections::HashMap;
use std::fmt;
use std::str::FromStr;
use std::sync::{Arc, Mutex};

/// Regional caps of single teams, `TEAM_CONCURRENCY_OVERRIDES`:
/// `team_id:cap` pairs, comma-separated.
#[derive(Clone, Debug, Default, PartialEq, Eq)]
pub struct TeamCapOverrides(pub HashMap<i64, usize>);

impl FromStr for TeamCapOverrides {
    type Err = String;

    fn from_str(s: &str) -> Result<Self, Self::Err> {
        let mut caps = HashMap::new();
        for pair in s.split(',').map(str::trim).filter(|p| !p.is_empty()) {
            let parsed = pair.split_once(':').and_then(|(team, cap)| {
                Some((
                    team.trim().parse::<i64>().ok()?,
                    cap.trim().parse::<usize>().ok()?,
                ))
            });
            let Some((team, cap)) = parsed else {
                return Err(format!(
                    "'{pair}' is not a team_id:cap pair in TEAM_CONCURRENCY_OVERRIDES"
                ));
            };
            if caps.insert(team, cap).is_some() {
                return Err(format!(
                    "team {team} is listed twice in TEAM_CONCURRENCY_OVERRIDES"
                ));
            }
        }
        Ok(Self(caps))
    }
}

/// The share of a regional cap one replica enforces. Never 0 unless the
/// regional cap is 0, so a small cap still admits a call per replica.
pub fn replica_share(regional: usize, replicas: usize) -> usize {
    if regional == 0 {
        return 0;
    }
    (regional / replicas.max(1)).max(1)
}

/// Per-team in-flight counts on this replica.
pub struct TeamLimits {
    default_cap: usize,
    overrides: HashMap<i64, usize>,
    in_flight: Mutex<HashMap<i64, usize>>,
}

impl fmt::Debug for TeamLimits {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.debug_struct("TeamLimits")
            .field("default_cap", &self.default_cap)
            .field("overrides", &self.overrides.len())
            .finish()
    }
}

impl TeamLimits {
    /// `regional_cap` and `overrides` are for the whole region; each is
    /// divided by `replicas`.
    pub fn new(regional_cap: usize, overrides: &TeamCapOverrides, replicas: usize) -> Self {
        Self {
            default_cap: replica_share(regional_cap, replicas),
            overrides: overrides
                .0
                .iter()
                .map(|(team, cap)| (*team, replica_share(*cap, replicas)))
                .collect(),
            in_flight: Mutex::new(HashMap::new()),
        }
    }

    /// The cap this replica enforces for `team_id`.
    pub fn cap(&self, team_id: i64) -> usize {
        self.overrides
            .get(&team_id)
            .copied()
            .unwrap_or(self.default_cap)
    }

    /// Take a slot for one call of `team_id`, or `None` when the team is at
    /// its cap. The slot is free again when the permit is dropped.
    pub fn try_acquire(self: &Arc<Self>, team_id: i64) -> Option<TeamPermit> {
        let cap = self.cap(team_id);
        let mut in_flight = self.in_flight.lock().unwrap_or_else(|p| p.into_inner());
        let count = in_flight.entry(team_id).or_insert(0);
        if *count >= cap {
            if *count == 0 {
                in_flight.remove(&team_id);
            }
            return None;
        }
        *count += 1;
        Some(TeamPermit {
            limits: Arc::clone(self),
            team_id,
        })
    }

    /// Calls of `team_id` in flight on this replica.
    pub fn in_flight(&self, team_id: i64) -> usize {
        self.in_flight
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .get(&team_id)
            .copied()
            .unwrap_or(0)
    }

    /// Teams with a call in flight. Idle teams take no memory.
    pub fn tracked_teams(&self) -> usize {
        self.in_flight
            .lock()
            .unwrap_or_else(|p| p.into_inner())
            .len()
    }
}

/// One call's slot in its team's cap.
pub struct TeamPermit {
    limits: Arc<TeamLimits>,
    team_id: i64,
}

impl Drop for TeamPermit {
    fn drop(&mut self) {
        let mut in_flight = self
            .limits
            .in_flight
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        if let Some(count) = in_flight.get_mut(&self.team_id) {
            *count -= 1;
            if *count == 0 {
                in_flight.remove(&self.team_id);
            }
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn test_replica_share() {
        let cases = [
            (60, 3, 20),
            (61, 3, 20),
            (2, 3, 1),
            (0, 3, 0),
            (10, 0, 10),
            (10, 1, 10),
        ];
        for (regional, replicas, expected) in cases {
            assert_eq!(
                replica_share(regional, replicas),
                expected,
                "{regional}/{replicas}"
            );
        }
    }

    #[test]
    fn test_overrides_parse() {
        let parsed: TeamCapOverrides = " 2:300, 7:0 ,".parse().unwrap();
        assert_eq!(parsed.0, HashMap::from([(2, 300), (7, 0)]));
        assert!("".parse::<TeamCapOverrides>().unwrap().0.is_empty());
        for bad in ["2", "2:x", "x:2", "2:-1", "2:3,2:4"] {
            assert!(bad.parse::<TeamCapOverrides>().is_err(), "{bad}");
        }
    }

    #[test]
    fn test_cap_per_team_and_release() {
        let overrides = TeamCapOverrides(HashMap::from([(2, 9), (3, 0)]));
        let limits = Arc::new(TeamLimits::new(6, &overrides, 3));
        assert_eq!(limits.cap(1), 2);
        assert_eq!(limits.cap(2), 3);
        assert_eq!(limits.cap(3), 0);

        let first = limits.try_acquire(1).unwrap();
        let second = limits.try_acquire(1).unwrap();
        assert!(limits.try_acquire(1).is_none());
        assert!(
            limits.try_acquire(2).is_some(),
            "another team has its own cap"
        );
        assert!(limits.try_acquire(3).is_none(), "a cap of 0 admits nothing");

        drop(first);
        assert_eq!(limits.in_flight(1), 1);
        let third = limits.try_acquire(1).unwrap();
        drop(second);
        drop(third);
        assert_eq!(limits.in_flight(1), 0);
        assert_eq!(limits.tracked_teams(), 0, "idle teams are forgotten");
    }
}
