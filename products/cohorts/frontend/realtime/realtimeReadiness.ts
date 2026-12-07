import type { CohortRealtimeReadinessApi } from '../generated/api.schemas'

// While history is being built, flags can't target the cohort yet, so the page keeps asking. The
// build takes tens of minutes, so this is slow polling, unlike the 1s loop the daily calculation uses.
export const REALTIME_POLL_INTERVAL_MS = 15_000

// A queued build and a running one are recorded in two places that do not overlap: a Redis key
// that expires exactly when the run-creation task fires, and the run row that task writes after sizing it. A
// poll landing between the two reads `needs_attention` for a build that is fine, so a cohort seen
// building keeps being checked for about three minutes. Long enough to cross that gap, and bounded, so
// a cohort nothing is preparing is not polled for as long as its page stays open.
export const READINESS_GRACE_POLLS = 12

// An instance that can't send email must not promise one, so callers pass `email_service_available` from preflight.
export const readyNotificationText = (emailServiceAvailable: boolean): string =>
    emailServiceAvailable
        ? "We'll notify you in PostHog and by email when it's ready."
        : "We'll notify you when it's ready."

export const isBuildingHistory = (cohort: { realtime?: CohortRealtimeReadinessApi | null } | undefined): boolean =>
    cohort?.realtime?.state === 'building' || cohort?.realtime?.state === 'rebuilding'

export function dailyReasonSentence(realtime: CohortRealtimeReadinessApi): string | null {
    switch (realtime.reason) {
        case 'unsupported_criteria':
            return "One of its criteria can't be matched in real time, such as a sequence of events or a lifecycle criterion."
        case 'action_criteria':
            return "One of its criteria is an action, which real-time cohorts can't match on. Use events instead."
        case 'includes_non_realtime_cohort':
            return "It includes a cohort that isn't real-time. If that cohort is static, remove it from this cohort's criteria and target it alongside this cohort. Otherwise, save this cohort again once that cohort is real-time."
        case 'members_over_limit':
            // The API does not send this limit, so keep the number in sync with REALTIME_COHORT_MAX_PERSON_COUNT.
            return 'It has more than 20 million members, the most a real-time cohort can have.'
        case 'test_account_filter':
            return 'Real-time cohorts can\'t apply "Filter out internal and test users", which is on for this cohort. Turn it off in the cohort\'s criteria, then save the cohort.'
        case 'history_over_limit':
            return realtime.history_limit_days === null
                ? null
                : `Real-time cohorts on your plan can look back at most ${realtime.history_limit_days} days, and its criteria look back further. Its members come from the once-a-day calculation, which feature flags can't read.`
        default:
            return null
    }
}

/** Why PostHog can't prepare a cohort's criteria in realtime, as a sentence, or null when the reason is not one of those. */
export function unpreparableReasonSentence(realtime: CohortRealtimeReadinessApi): string | null {
    switch (realtime.reason) {
        case 'unsupported_time_range':
            return "One of its event criteria uses a time range real-time cohorts don't support. Use a range of whole days back from today, such as the last 7 days, then save the cohort."
        case 'negated_criteria':
            return 'Some people match it only through negated criteria, such as "Did not complete event". Put each negated criterion in a group that matches all criteria and includes one that isn\'t negated, then save the cohort.'
        case 'history_over_limit':
            return realtime.history_limit_days === null
                ? null
                : `Real-time cohorts on your plan can look back at most ${realtime.history_limit_days} days, and its criteria look back further. Shorten the time range in its criteria to turn real-time on.`
        default:
            return null
    }
}

/** What feature flags can't do with an `off` cohort that can't be turned on or a `needs_attention` cohort PostHog can't prepare, and why, or null for any other cohort. */
export function unpreparableExplanation(realtime: CohortRealtimeReadinessApi): string | null {
    switch (realtime.state) {
        case 'off':
            return realtime.reason
                ? `Real-time can't be turned on for this cohort, so feature flags can't target it. ${unpreparableReasonSentence(realtime) ?? ''}`.trim()
                : null
        case 'needs_attention': {
            const sentence = unpreparableReasonSentence(realtime)
            return sentence ? `Feature flags can't target this cohort. ${sentence}` : null
        }
        default:
            return null
    }
}

/** Whether to offer the switch on an `off` cohort. The server refuses one with a reason, and can still refuse one without. False for every other state. */
export const canTurnOnRealtime = (realtime: CohortRealtimeReadinessApi | null | undefined): boolean =>
    realtime?.state === 'off' && !realtime.reason
