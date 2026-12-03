use std::num::NonZeroU64;

use common_kafka_consumer::Charge;

use crate::charge_limit::{Axis, ChargeLimit};

#[derive(Debug, Clone, Copy)]
struct Limits {
    pause_at: ChargeLimit,
    resume_at: ChargeLimit,
}

/// A partition's charge at two stages. `open` is delivered and not yet
/// complete; `uncommitted` is delivered and not yet passed by a commit, so it
/// includes `open`.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub(crate) struct Outstanding {
    pub(crate) open: Charge,
    pub(crate) uncommitted: Charge,
}

impl Outstanding {
    /// The charge the partition budget and the in-flight limit count. Events
    /// count until a commit passes them, because they bound the replay after
    /// a restart. Bytes count until a completion, because they bound the
    /// message bodies the consumer holds, and the transport drops a body when
    /// its message completes.
    pub(crate) fn counted(&self) -> Charge {
        Charge {
            events: self.uncommitted.events,
            bytes: self.open.bytes,
        }
    }
}

/// Counts the whole charge as open, so the counted charge is the charge.
#[cfg(test)]
impl From<Charge> for Outstanding {
    fn from(charge: Charge) -> Self {
        Self {
            open: charge,
            uncommitted: charge,
        }
    }
}

#[derive(Debug, Clone, Copy)]
pub struct BudgetLimits {
    limits: Option<Limits>,
}

impl BudgetLimits {
    pub fn unset() -> Self {
        Self { limits: None }
    }

    /// With neither axis set the budget is unset.
    pub fn new(
        events: Option<NonZeroU64>,
        bytes: Option<NonZeroU64>,
        low_watermark: f64,
    ) -> Result<Self, String> {
        if !(low_watermark > 0.0 && low_watermark <= 1.0) {
            return Err(format!(
                "the low watermark must be above 0 and at most 1, got {low_watermark}"
            ));
        }
        let pause_at = ChargeLimit::new(events, bytes);
        if !pause_at.is_set() {
            return Ok(Self::unset());
        }
        Ok(Self {
            limits: Some(Limits {
                pause_at,
                resume_at: pause_at.scaled(low_watermark),
            }),
        })
    }

    pub fn is_set(&self) -> bool {
        self.limits.is_some()
    }

    pub fn sets_both_axes(&self) -> bool {
        self.limits
            .is_some_and(|limits| limits.pause_at.sets_both_axes())
    }

    pub(crate) fn pause_axis(&self, counted: Charge) -> Option<Axis> {
        self.limits
            .and_then(|limits| limits.pause_at.reached_axis(counted))
    }

    pub(crate) fn resumes(&self, counted: Charge) -> bool {
        self.limits
            .is_none_or(|limits| !limits.resume_at.reached(counted))
    }
}

#[cfg(test)]
mod tests {
    use rstest::rstest;

    use super::*;

    fn limits(events: u64, bytes: u64, low_watermark: f64) -> BudgetLimits {
        BudgetLimits::new(
            NonZeroU64::new(events),
            NonZeroU64::new(bytes),
            low_watermark,
        )
        .expect("valid limits")
    }

    fn charge(events: u64, bytes: u64) -> Charge {
        Charge { events, bytes }
    }

    #[rstest]
    #[case::below_both_limits(charge(9, 999), None)]
    #[case::at_the_event_limit(charge(10, 0), Some(Axis::Events))]
    #[case::at_the_byte_limit(charge(0, 1000), Some(Axis::Bytes))]
    #[case::at_both_limits(charge(10, 1000), Some(Axis::Events))]
    fn a_partition_pauses_on_the_axis_that_reaches_its_limit(
        #[case] counted: Charge,
        #[case] expected: Option<Axis>,
    ) {
        assert_eq!(limits(10, 1000, 0.8).pause_axis(counted), expected);
    }

    #[rstest]
    #[case::between_the_watermark_and_the_limit(charge(9, 0), false)]
    #[case::at_the_watermark(charge(8, 0), false)]
    #[case::one_axis_still_at_the_watermark(charge(7, 800), false)]
    #[case::under_the_watermark_on_both_axes(charge(7, 799), true)]
    fn a_partition_resumes_under_the_watermark_on_every_axis(
        #[case] counted: Charge,
        #[case] expected: bool,
    ) {
        assert_eq!(limits(10, 1000, 0.8).resumes(counted), expected);
    }

    #[test]
    fn a_full_watermark_resumes_only_below_the_limit() {
        let limits = limits(10, 0, 1.0);

        assert!(limits.pause_axis(charge(10, 0)).is_some());
        assert!(!limits.resumes(charge(10, 0)));
        assert!(limits.resumes(charge(9, 0)));
    }

    #[test]
    fn a_limit_above_float_precision_resumes_only_below_the_limit() {
        let limit = (1 << 53) + 3;
        let limits = limits(limit, 0, 1.0);

        assert!(limits.pause_axis(charge(limit, 0)).is_some());
        assert!(!limits.resumes(charge(limit, 0)));
    }

    #[rstest]
    #[case::events(limits(1, 0, 0.8), charge(1, 0))]
    #[case::bytes(limits(0, 1, 0.8), charge(0, 1))]
    fn a_limit_of_one_resumes_once_fully_refunded(
        #[case] limits: BudgetLimits,
        #[case] at_the_limit: Charge,
    ) {
        assert!(limits.pause_axis(at_the_limit).is_some());
        assert!(limits.resumes(Charge::ZERO));
    }

    #[test]
    fn unset_limits_never_pause() {
        let limits = BudgetLimits::new(None, None, 0.8).expect("unset is valid");
        assert!(!limits.is_set());
        assert_eq!(limits.pause_axis(charge(u64::MAX, u64::MAX)), None);
    }

    #[test]
    fn events_count_until_a_commit_and_bytes_until_a_completion() {
        let outstanding = Outstanding {
            open: charge(1, 10),
            uncommitted: charge(9, 90),
        };

        assert_eq!(outstanding.counted(), charge(9, 10));
    }

    #[rstest]
    #[case::zero(0.0)]
    #[case::above_one(1.5)]
    #[case::negative(-0.5)]
    #[case::nan(f64::NAN)]
    fn a_watermark_outside_the_unit_interval_is_rejected(#[case] low_watermark: f64) {
        assert!(BudgetLimits::new(NonZeroU64::new(10), None, low_watermark).is_err());
    }
}
