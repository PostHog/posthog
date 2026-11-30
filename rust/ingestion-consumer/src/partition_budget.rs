use std::num::NonZeroU64;

use common_kafka_consumer::Charge;

use crate::charge_limit::ChargeLimit;

#[derive(Debug, Clone, Copy)]
struct Limits {
    pause_at: ChargeLimit,
    resume_at: ChargeLimit,
    low_watermark: f64,
}

impl Limits {
    fn new(pause_at: ChargeLimit, low_watermark: f64) -> Self {
        Self {
            pause_at,
            resume_at: pause_at.scaled(low_watermark),
            low_watermark,
        }
    }
}

/// A partition's charge at two stages. `open` is delivered and not yet
/// complete; `uncommitted` is delivered and not yet passed by a commit, so it
/// includes `open`.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub(crate) struct Outstanding {
    pub(crate) open: Charge,
    pub(crate) uncommitted: Charge,
}

/// Counts the whole charge as open. Only tests without a span pass a bare
/// charge, and without a span the budget never reads the open charge.
#[cfg(test)]
impl From<Charge> for Outstanding {
    fn from(charge: Charge) -> Self {
        Self {
            open: charge,
            uncommitted: charge,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum PauseCause {
    Budget,
    Span,
}

#[derive(Debug, Clone, Copy)]
pub struct BudgetLimits {
    limits: Option<Limits>,
    span: Option<Limits>,
}

impl BudgetLimits {
    pub fn unset() -> Self {
        Self {
            limits: None,
            span: None,
        }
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
            limits: Some(Limits::new(pause_at, low_watermark)),
            span: None,
        })
    }

    pub fn with_span(
        self,
        events: Option<NonZeroU64>,
        bytes: Option<NonZeroU64>,
    ) -> Result<Self, String> {
        let pause_at = ChargeLimit::new(events, bytes);
        if !pause_at.is_set() {
            return Ok(self);
        }
        let Some(budget) = self.limits else {
            return Err("a span needs a budget".to_string());
        };
        if !pause_at.at_least(&budget.pause_at) {
            return Err("the span must be at least the budget on every axis".to_string());
        }
        Ok(Self {
            span: Some(Limits::new(pause_at, budget.low_watermark)),
            ..self
        })
    }

    pub fn is_set(&self) -> bool {
        self.limits.is_some()
    }

    pub fn sets_both_axes(&self) -> bool {
        self.limits
            .is_some_and(|limits| limits.pause_at.sets_both_axes())
    }

    pub fn has_span(&self) -> bool {
        self.span.is_some()
    }

    pub(crate) fn span(&self) -> Option<ChargeLimit> {
        self.span.map(|span| span.pause_at)
    }

    pub(crate) fn pauses(&self, charge: Charge) -> bool {
        self.limits
            .is_some_and(|limits| limits.pause_at.reached(charge))
    }

    pub(crate) fn resumes(&self, charge: Charge) -> bool {
        self.limits
            .is_none_or(|limits| !limits.resume_at.reached(charge))
    }

    /// Without a span the budget bounds the uncommitted charge. With one, the
    /// budget bounds the open charge and the span bounds the uncommitted
    /// charge, so finished work held behind an unfinished offset pauses the
    /// partition only at the span.
    pub(crate) fn pause_cause(&self, outstanding: Outstanding) -> Option<PauseCause> {
        let Some(span) = self.span else {
            return self
                .pauses(outstanding.uncommitted)
                .then_some(PauseCause::Budget);
        };
        if self.pauses(outstanding.open) {
            Some(PauseCause::Budget)
        } else if span.pause_at.reached(outstanding.uncommitted) {
            Some(PauseCause::Span)
        } else {
            None
        }
    }

    pub(crate) fn resumes_with(&self, outstanding: Outstanding) -> bool {
        let Some(span) = self.span else {
            return self.resumes(outstanding.uncommitted);
        };
        self.resumes(outstanding.open) && !span.resume_at.reached(outstanding.uncommitted)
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

    struct Observed {
        uncommitted: Charge,
        expected: bool,
    }

    #[rstest]
    #[case::below_both_limits(Observed { uncommitted: charge(9, 999), expected: false })]
    #[case::at_the_event_limit(Observed { uncommitted: charge(10, 0), expected: true })]
    #[case::at_the_byte_limit(Observed { uncommitted: charge(0, 1000), expected: true })]
    fn a_partition_pauses_when_either_axis_reaches_its_limit(#[case] observed: Observed) {
        assert_eq!(
            limits(10, 1000, 0.8).pauses(observed.uncommitted),
            observed.expected
        );
    }

    #[rstest]
    #[case::between_the_watermark_and_the_limit(Observed { uncommitted: charge(9, 0), expected: false })]
    #[case::at_the_watermark(Observed { uncommitted: charge(8, 0), expected: false })]
    #[case::one_axis_still_at_the_watermark(Observed { uncommitted: charge(7, 800), expected: false })]
    #[case::under_the_watermark_on_both_axes(Observed { uncommitted: charge(7, 799), expected: true })]
    fn a_partition_resumes_under_the_watermark_on_every_axis(#[case] observed: Observed) {
        assert_eq!(
            limits(10, 1000, 0.8).resumes(observed.uncommitted),
            observed.expected
        );
    }

    #[test]
    fn a_full_watermark_resumes_only_below_the_limit() {
        let limits = limits(10, 0, 1.0);

        assert!(limits.pauses(charge(10, 0)));
        assert!(!limits.resumes(charge(10, 0)));
        assert!(limits.resumes(charge(9, 0)));
    }

    #[test]
    fn a_limit_above_float_precision_resumes_only_below_the_limit() {
        let limit = (1 << 53) + 3;
        let limits = limits(limit, 0, 1.0);

        assert!(limits.pauses(charge(limit, 0)));
        assert!(!limits.resumes(charge(limit, 0)));
    }

    #[rstest]
    #[case::events(limits(1, 0, 0.8), charge(1, 0))]
    #[case::bytes(limits(0, 1, 0.8), charge(0, 1))]
    fn a_limit_of_one_resumes_once_fully_refunded(
        #[case] limits: BudgetLimits,
        #[case] at_the_limit: Charge,
    ) {
        assert!(limits.pauses(at_the_limit));
        assert!(limits.resumes(Charge::ZERO));
    }

    #[test]
    fn unset_limits_never_pause() {
        let limits = BudgetLimits::new(None, None, 0.8).expect("unset is valid");
        assert!(!limits.is_set());
        assert!(!limits.pauses(charge(u64::MAX, u64::MAX)));
    }

    fn with_a_span(budget_events: u64, span_events: u64) -> BudgetLimits {
        BudgetLimits::new(NonZeroU64::new(budget_events), None, 0.8)
            .and_then(|limits| limits.with_span(NonZeroU64::new(span_events), None))
            .expect("valid limits")
    }

    fn outstanding(open: u64, uncommitted: u64) -> Outstanding {
        Outstanding {
            open: charge(open, 0),
            uncommitted: charge(uncommitted, 0),
        }
    }

    #[rstest]
    #[case::under_both_limits(with_a_span(10, 20), outstanding(9, 19), None)]
    #[case::open_at_the_budget(with_a_span(10, 20), outstanding(10, 10), Some(PauseCause::Budget))]
    #[case::finished_work_past_the_budget(with_a_span(10, 20), outstanding(1, 19), None)]
    #[case::uncommitted_at_the_span(
        with_a_span(10, 20),
        outstanding(1, 20),
        Some(PauseCause::Span)
    )]
    #[case::both_at_their_limits(
        with_a_span(10, 20),
        outstanding(10, 20),
        Some(PauseCause::Budget)
    )]
    #[case::finished_work_at_the_budget_without_a_span(
        limits(10, 0, 0.8),
        outstanding(0, 10),
        Some(PauseCause::Budget)
    )]
    fn a_span_moves_the_budget_to_the_open_charge(
        #[case] limits: BudgetLimits,
        #[case] outstanding: Outstanding,
        #[case] expected: Option<PauseCause>,
    ) {
        assert_eq!(limits.pause_cause(outstanding), expected);
    }

    #[rstest]
    #[case::both_under_their_watermarks(with_a_span(10, 20), outstanding(7, 15), true)]
    #[case::open_at_the_budget_watermark(with_a_span(10, 20), outstanding(8, 15), false)]
    #[case::uncommitted_at_the_span_watermark(with_a_span(10, 20), outstanding(0, 16), false)]
    #[case::finished_work_at_the_watermark_without_a_span(
        limits(10, 0, 0.8),
        outstanding(0, 8),
        false
    )]
    fn with_a_span_a_partition_resumes_under_both_watermarks(
        #[case] limits: BudgetLimits,
        #[case] outstanding: Outstanding,
        #[case] expected: bool,
    ) {
        assert_eq!(limits.resumes_with(outstanding), expected);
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
