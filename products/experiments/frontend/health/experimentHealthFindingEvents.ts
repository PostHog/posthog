import { dayjs } from 'lib/dayjs'
import posthog from 'lib/posthog-typed'
import type {
    ExperimentHealthLoadTrigger,
    ExperimentWarning,
    ExperimentWarningKey,
} from 'scenes/experiments/experimentLogic'

import type {
    ExperimentExposureCriteria,
    ExperimentExposureHealthCheck,
    ExperimentExposureHealthFinding,
    ExperimentExposureQueryResponse,
} from '~/queries/schema/schema-general'
import type { Experiment } from '~/types'

import { isLegacyExperiment } from 'products/experiments/frontend/utils'

import { EXPERIMENT_VARIANT_MULTIPLE } from '../constants'
import { getExperimentStatus } from '../experimentStatus'
import type {
    ExperimentHealthApi,
    ExperimentHealthCheckResultApi,
    ExperimentHealthFindingApi,
} from '../generated/api.schemas'
import { getTotalExposures, hasSampleRatioMismatch } from './exposureHealth'
import { healthCheckShowsDecidingValue } from './healthCheckValues'
import { type HealthPanelCheck, countHealthChecks } from './healthPanelChecks'
import { type HealthPanelFinding, healthIssues } from './healthPanelFindings'

// pinned: `finding_code` property values. Insights group and filter on them, so a rename breaks those insights.
export type ExperimentHealthFindingCode =
    | 'flag_off_while_running'
    | 'variant_shipped_while_running'
    | 'flag_live_after_end'
    | 'flag_live_before_launch'
    | 'bias_risk_multiple_excluded'
    | 'multiple_variants_share'
    | 'srm'
    | 'zero_exposures'
    | 'test_account_filter_removes_exposures'
    | 'unserved_variant_exposures'
    | 'events_billing_limit'
    | 'feature_flags_billing_limit'
    | 'no_metric'
    | 'metric_event_not_ingested'
    | 'metric_uses_feature_flag_called'
    | 'metric_cannot_compile'
    | 'metric_calculation_failed'
    | 'metric_all_zero'
    | 'exposure_criteria_cannot_match'
    | 'exposure_filter_on_dynamic_cohort'
    | 'forced_variant_release_condition'
    | 'flag_variants_mismatch'
    | 'split_changed_mid_run'
    | 'bucketing_changed_mid_run'
    | 'release_conditions_changed_mid_run'
    | 'new_flag_no_traffic'
    | 'early_significance'
    | 'metrics_not_matured'
    | 'result_ready'
    | 'secondary_significance'
    | 'flag_shared'
    | 'stale_experiment'
    | 'exposure_rows_left_out'
    | 'pre_exposure_difference'
    | 'rule_changed_since_launch'

export interface ExperimentHealthFinding {
    code: ExperimentHealthFindingCode
    /** The server finding's subcode, or the warning key of a separate warning. It must not hold customer text. */
    subcode?: string
    /** Set for a server finding. The separate warnings have none. */
    severity?: ExperimentHealthFindingApi['severity']
    /** The server finding's reason: a pinned qualifier below the subcode, never customer text. */
    reason?: string
}

// pinned: `open_kind` property values, for the same reason as the codes above.
// Every kind is a reader's choice. The `_issue` kinds are the panel's previous and next issue buttons, and `overview` is
// a count on the overview. Insights that count clicks on a finding's list item read `why`. A finding that the panel
// opens without a click sends `experiment health finding opened by default` instead, so this event keeps counting
// choices only.
export type ExperimentHealthFindingOpenKind = 'evidence' | 'docs' | 'why' | 'next_issue' | 'previous_issue' | 'overview'

// pinned: `action_kind` property values, for the same reason as the codes above.
export type ExperimentHealthFindingActionKind =
    | 'adjust_distribution'
    | 'use_first_seen_variant'
    | 'open_feature_flag'
    | 'open_feature_flag_history'
    | 'edit_exposure_criteria'
    | 'edit_release_conditions'
    | 'add_primary_metric'
    | 'add_secondary_metric'
    | 'end_experiment'
    | 'freeze_exposure'
    | 'move_start_date'
    | 'show_setup_code'

// pinned: `rating` property values, for the same reason as the codes above.
export type ExperimentHealthFindingRating = 'up' | 'down'

const EXPERIMENT_WARNING_FINDING_CODES: Record<ExperimentWarningKey, ExperimentHealthFindingCode> = {
    running_but_flag_disabled: 'flag_off_while_running',
    running_but_no_rollout: 'flag_off_while_running',
    running_but_single_variant_shipped: 'variant_shipped_while_running',
    ended_but_multiple_variants_rolled_out: 'flag_live_after_end',
    not_started_but_multiple_variants_rolled_out: 'flag_live_before_launch',
}

const FLAG_STATE_FINDING_CODES: ReadonlySet<ExperimentHealthFindingCode> = new Set(
    Object.values(EXPERIMENT_WARNING_FINDING_CODES)
)

// pinned: `opened_from` property values of `experiment health checks opened`.
export type ExperimentHealthChecksOpenedFrom = 'meta_bar' | 'tab' | 'exposures_card'

// pinned: `health_ui` property values. Insights compare the server's findings with the separate warnings on them.
// 'panel' means the page shows the server's findings: in the health tab, with a count of the issues in the chip
// next to the experiment's status.
export type ExperimentHealthUi = 'panel' | 'warnings'

export function experimentHealthUi(experiment: Experiment, showsServerHealth: boolean): ExperimentHealthUi {
    // A legacy experiment opens the legacy view, which shows the separate warnings also when the page shows
    // the server's findings.
    return showsServerHealth && !isLegacyExperiment(experiment) ? 'panel' : 'warnings'
}

export function healthFindingForExperimentWarning(warningKey: ExperimentWarningKey): ExperimentHealthFinding {
    return { code: EXPERIMENT_WARNING_FINDING_CODES[warningKey], subcode: warningKey }
}

function isExperimentWarningKey(subcode: string | null): subcode is ExperimentWarningKey {
    return subcode !== null && Object.hasOwn(EXPERIMENT_WARNING_FINDING_CODES, subcode)
}

/** The flag-state warning among the server's findings. The server sends the warning key as the subcode. */
export function experimentWarningFromHealth(health: ExperimentHealthApi): ExperimentWarning | null {
    for (const finding of health.findings) {
        const { subcode } = finding
        if (isExperimentWarningKey(subcode) && EXPERIMENT_WARNING_FINDING_CODES[subcode] === finding.code) {
            if (subcode !== 'running_but_single_variant_shipped') {
                return { key: subcode }
            }
            const variantKey = finding.evidence.variant_key
            return { key: subcode, variantKey: typeof variantKey === 'string' ? variantKey : null }
        }
    }
    return null
}

// These events are read in aggregate, so they carry ids, codes and counts only. The experiment
// name, the flag key and the metric definitions are customer text, so do not spread
// `getEventPropertiesForExperiment` in.
function healthFindingEventProperties(
    experiment: Experiment,
    finding: ExperimentHealthFinding,
    healthUi: ExperimentHealthUi
): Record<string, string | number | null> {
    return {
        experiment_id: experiment.id,
        experiment_status: getExperimentStatus(experiment),
        experiment_days_since_start: experiment.start_date ? dayjs().diff(experiment.start_date, 'day') : null,
        finding_code: finding.code,
        finding_subcode: finding.subcode ?? null,
        finding_severity: finding.severity ?? null,
        finding_reason: finding.reason ?? null,
        health_ui: healthUi,
        surface: 'experiment_page',
        // The value the backend reports for a request from the web app, so one breakdown covers both.
        source: 'web',
    }
}

function trackedHealthFinding({
    code,
    subcode,
    severity,
    reason,
}: ExperimentHealthFindingApi | ExperimentExposureHealthFinding): string {
    // pinned: `code:subcode:severity:reason`, as on the server's `experiment launched`. Insights split each string
    // on `:`, so every field is present, empty when the finding has none.
    return [code, subcode ?? '', severity, reason ?? ''].join(':')
}

function trackedHealthCheck({
    key,
    status,
    reason,
}: ExperimentHealthCheckResultApi | ExperimentExposureHealthCheck): string {
    // pinned: `key:status:reason`. Only not_checked keeps its reason, because that status leaves a blind spot: the
    // problem the check looks for can be present without a finding. Insights split each string on the first two `:`.
    return [key, status, status === 'not_checked' ? (reason ?? '') : ''].join(':')
}

function trackedHealthChecks(
    checks: (ExperimentHealthCheckResultApi | ExperimentExposureHealthCheck)[] | null | undefined
): string[] | null {
    return checks ? checks.map(trackedHealthCheck) : null
}

// pinned: `code:subcode`, the key the health panel gives a finding.
function healthFindingKeys(health: ExperimentHealthApi): string[] {
    return health.findings.map(({ code, subcode }) => `${code}:${subcode ?? ''}`)
}

export function captureExperimentHealthFindingShown(
    experiment: Experiment,
    finding: ExperimentHealthFinding,
    healthUi: ExperimentHealthUi
): void {
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture('experiment health finding shown', healthFindingEventProperties(experiment, finding, healthUi))
}

export function captureExperimentHealthFindingOpened(
    experiment: Experiment,
    finding: ExperimentHealthFinding,
    healthUi: ExperimentHealthUi,
    openKind: ExperimentHealthFindingOpenKind
): void {
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture('experiment health finding opened', {
        ...healthFindingEventProperties(experiment, finding, healthUi),
        open_kind: openKind,
    })
}

export function captureExperimentHealthFindingOpenedByDefault(
    experiment: Experiment,
    finding: ExperimentHealthFinding,
    healthUi: ExperimentHealthUi
): void {
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture(
        'experiment health finding opened by default',
        healthFindingEventProperties(experiment, finding, healthUi)
    )
}

export function captureExperimentHealthFindingActedOn(
    experiment: Experiment,
    finding: ExperimentHealthFinding,
    healthUi: ExperimentHealthUi,
    actionKind: ExperimentHealthFindingActionKind
): void {
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture('experiment health finding acted on', {
        ...healthFindingEventProperties(experiment, finding, healthUi),
        action_kind: actionKind,
        // A click starts the action. The save that completes it happens in a modal or on another page.
        action_step: 'started',
    })
}

export function captureExperimentHealthFindingRated(
    experiment: Experiment,
    finding: ExperimentHealthFinding,
    healthUi: ExperimentHealthUi,
    rating: ExperimentHealthFindingRating
): void {
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture('experiment health finding rated', {
        ...healthFindingEventProperties(experiment, finding, healthUi),
        rating,
    })
}

/** The note a reader adds to a thumbs down. The `rated` event already counts the rating, so this one adds only the why. */
export function captureExperimentHealthFindingNoteSent(
    experiment: Experiment,
    finding: ExperimentHealthFinding,
    healthUi: ExperimentHealthUi,
    note: string
): void {
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture('experiment health finding note sent', {
        ...healthFindingEventProperties(experiment, finding, healthUi),
        // The reader's own words. It is the only free text on the finding events, and the reader chose to send it.
        note,
    })
}

export function captureExperimentHealthChecksOpened(
    experiment: Experiment,
    checks: HealthPanelCheck[],
    findings: HealthPanelFinding[],
    findingsLoaded: boolean,
    healthUi: ExperimentHealthUi,
    openedFrom: ExperimentHealthChecksOpenedFrom
): void {
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture('experiment health checks opened', {
        experiment_id: experiment.id,
        experiment_status: getExperimentStatus(experiment),
        health_ui: healthUi,
        // Counts the notes too. Insights that ask whether the reader had a problem read `health_issue_count`.
        health_finding_count: findings.length,
        // pinned: property name
        health_issue_count: healthIssues(findings).length,
        // pinned: property name. False while the health answer or the exposure answer is still loading. The zero
        // exposures finding comes from the exposure answer, so until it arrives the counts can miss it.
        health_findings_loaded: findingsLoaded,
        checks_passed: countHealthChecks(checks, 'passed'),
        checks_finding: countHealthChecks(checks, 'finding'),
        checks_not_applicable: countHealthChecks(checks, 'not_applicable'),
        checks_not_checked: countHealthChecks(checks, 'not_checked'),
        opened_from: openedFrom,
        surface: 'experiment_page',
    })
}

// pinned: `open_kind` property values of `experiment health check expanded`. `list` is a click on the check in the list,
// and `overview` is a count on the overview, which opens the first check with that outcome. Events from before the
// overview counts carry none and mean the list.
export type ExperimentHealthCheckOpenKind = 'list' | 'overview'

export function captureExperimentHealthCheckExpanded(
    experiment: Experiment,
    check: HealthPanelCheck,
    healthUi: ExperimentHealthUi,
    openKind: ExperimentHealthCheckOpenKind
): void {
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture('experiment health check expanded', {
        experiment_id: experiment.id,
        experiment_status: getExperimentStatus(experiment),
        health_ui: healthUi,
        check_key: check.key,
        check_status: check.status,
        // pinned: property name. It means that the check shows the value that decided its status.
        check_has_measurement: healthCheckShowsDecidingValue(check),
        open_kind: openKind,
        surface: 'experiment_page',
    })
}

// pinned: `summary_view` property values. Events from before the setup had its own entry carry none and mean the
// overview, which showed the setup and analysis too.
export type ExperimentHealthSummaryView = 'overview' | 'setup'

export function captureExperimentHealthSummaryOpened(
    experiment: Experiment,
    checks: HealthPanelCheck[],
    findingCount: number,
    healthUi: ExperimentHealthUi,
    view: ExperimentHealthSummaryView
): void {
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture('experiment health summary opened', {
        experiment_id: experiment.id,
        experiment_status: getExperimentStatus(experiment),
        health_ui: healthUi,
        health_finding_count: findingCount,
        checks_passed: countHealthChecks(checks, 'passed'),
        checks_finding: countHealthChecks(checks, 'finding'),
        summary_view: view,
        surface: 'experiment_page',
    })
}

export function captureExperimentHealthCheckListToggled(
    experiment: Experiment,
    checks: HealthPanelCheck[],
    expanded: boolean,
    healthUi: ExperimentHealthUi
): void {
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture('experiment health check list toggled', {
        experiment_id: experiment.id,
        experiment_status: getExperimentStatus(experiment),
        health_ui: healthUi,
        expanded,
        checks_passed: countHealthChecks(checks, 'passed'),
        checks_not_applicable: countHealthChecks(checks, 'not_applicable'),
        checks_not_checked: countHealthChecks(checks, 'not_checked'),
        surface: 'experiment_page',
    })
}

/**
 * Compares the page's own rules with the server's checks for one experiment load. A `_browser` value is the
 * result of the page's rule, and a `_server` value is the result of the server's check.
 *
 * `health` is null when the request failed. The event then has `request_failed` set, and its finding and
 * `_server` values are null. A failed request still reports `duration_ms`, so a request that times out
 * counts in the slow tail of the request time.
 */
export function captureExperimentHealthChecked(
    experiment: Experiment,
    health: ExperimentHealthApi | null,
    healthUi: ExperimentHealthUi,
    browserWarning: ExperimentWarning | null,
    browserNoMetricsWarning: boolean,
    durationMs: number
): void {
    const findings = health?.findings ?? null
    const flagStateFinding = findings?.find((finding) => FLAG_STATE_FINDING_CODES.has(finding.code))
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture('experiment health checked', {
        experiment_id: experiment.id,
        experiment_status: getExperimentStatus(experiment),
        health_ui: healthUi,
        request_failed: health === null,
        duration_ms: durationMs,
        health_finding_codes: findings?.map((finding) => finding.code) ?? null,
        // pinned: `code:subcode`, as on the server's `experiment launched`. The code prefix keeps a subcode
        // unambiguous when two codes use the same subcode.
        health_finding_subcodes:
            findings?.flatMap(({ code, subcode }) => (subcode ? [`${code}:${subcode}`] : [])) ?? null,
        health_findings: findings?.map(trackedHealthFinding) ?? null,
        health_finding_count: findings?.length ?? null,
        health_checks: trackedHealthChecks(health?.checks),
        oldest_check_data_age_hours: oldestCheckDataAgeHours(health?.checks),
        flag_state_browser: browserWarning?.key ?? null,
        // The server sends the warning key as the subcode. A finding without one still differs from no finding.
        flag_state_server: flagStateFinding ? (flagStateFinding.subcode ?? flagStateFinding.code) : null,
        no_metric_browser: browserNoMetricsWarning,
        no_metric_server: findings ? findings.some((finding) => finding.code === 'no_metric') : null,
    })
}

/** How many hours before now the oldest data that a check read ends. Null without checks. */
function oldestCheckDataAgeHours(checks: ExperimentHealthCheckResultApi[] | undefined): number | null {
    if (!checks?.length) {
        return null
    }
    const oldest = Math.min(...checks.map(({ as_of }) => dayjs(as_of).valueOf()))
    return Math.round(dayjs().diff(oldest, 'hour', true))
}

export function captureExperimentHealthRechecked(
    experiment: Experiment,
    before: ExperimentHealthApi | null,
    after: ExperimentHealthApi | null,
    healthUi: ExperimentHealthUi,
    changedInputs: string[] | null,
    trigger: ExperimentHealthLoadTrigger
): void {
    const keysBefore = before ? healthFindingKeys(before) : null
    const keysAfter = after ? healthFindingKeys(after) : null
    // pinned: analytics event name, so renaming it breaks insights
    posthog.capture('experiment health rechecked', {
        experiment_id: experiment.id,
        experiment_status: getExperimentStatus(experiment),
        health_ui: healthUi,
        request_failed: after === null,
        trigger,
        changed_inputs: changedInputs,
        health_findings: after?.findings.map(trackedHealthFinding) ?? null,
        resolved_findings: keysBefore && keysAfter ? keysBefore.filter((key) => !keysAfter.includes(key)) : null,
        new_findings: keysBefore && keysAfter ? keysAfter.filter((key) => !keysBefore.includes(key)) : null,
    })
}

interface ExposureHealthServerProperties {
    srm_server: boolean | null
    srm_subcode: string | null
    srm_reason: string | null
    zero_exposures_server: boolean | null
    zero_exposures_subcode: string | null
    zero_exposures_reason: string | null
    bias_risk_server: boolean | null
    exposure_health_findings: string[] | null
    exposure_health_checks: string[] | null
}

function exposureHealthServerProperties(
    findings: ExperimentExposureHealthFinding[] | null | undefined,
    checks: ExperimentExposureHealthCheck[] | null | undefined
): ExposureHealthServerProperties {
    const hasFinding = (code: ExperimentExposureHealthFinding['code']): boolean | null =>
        findings ? findings.some((finding) => finding.code === code) : null
    const srmFinding = findings?.find(({ code }) => code === 'srm')
    const zeroExposuresFinding = findings?.find(({ code }) => code === 'zero_exposures')
    return {
        srm_server: hasFinding('srm'),
        // pinned: analytics property, so renaming it breaks insights. Its values are the server's pinned subcodes.
        srm_subcode: srmFinding?.subcode ?? null,
        // pinned: analytics property, so renaming it breaks insights. Its values are the server's pinned reasons.
        srm_reason: srmFinding?.reason ?? null,
        zero_exposures_server: hasFinding('zero_exposures'),
        // pinned: analytics property, so renaming it breaks insights. Its values are the server's pinned subcodes.
        zero_exposures_subcode: zeroExposuresFinding?.subcode ?? null,
        // pinned: analytics property, so renaming it breaks insights. Its values are the server's pinned reasons.
        zero_exposures_reason: zeroExposuresFinding?.reason ?? null,
        bias_risk_server: hasFinding('bias_risk_multiple_excluded'),
        // pinned: analytics property, so renaming it breaks insights. Its values are `code:subcode:severity:reason`.
        exposure_health_findings: findings?.map(trackedHealthFinding) ?? null,
        // pinned: analytics property, so renaming it breaks insights. Its values are `key:status:reason`.
        exposure_health_checks: trackedHealthChecks(checks),
    }
}

/**
 * The exposure warnings render on one tab only, so a "shown" event cannot give the exposure state of
 * every load. `experiment results refresh completed` follows the exposure load on every tab.
 * `has_srm`, `has_bias_risk` and a zero `exposures_total` are the page's own rules. The `_server` values are
 * the server's checks on the same answer, null when the answer holds no server findings (a cached answer
 * from before the server ran them). `srm_subcode` and `zero_exposures_subcode` are the `subcode` of those findings, and
 * `srm_reason` and `zero_exposures_reason` their `reason`, each null without the finding or when it names none.
 * `exposure_health_findings` lists every server finding on the answer, in the format of `health_findings` on
 * `experiment health checked`, and `exposure_health_checks` the status of every exposure check, in the format of
 * `health_checks` there.
 */
export function exposureHealthEventProperties(
    exposures: ExperimentExposureQueryResponse | null | undefined,
    multipleVariantHandling: ExperimentExposureCriteria['multiple_variant_handling']
): ExposureHealthServerProperties & {
    exposures_total: number | null
    exposures_multiple: number | null
    has_srm: boolean | null
    has_bias_risk: boolean | null
} {
    const serverProperties = exposureHealthServerProperties(exposures?.health_findings, exposures?.health_checks)
    if (!exposures) {
        return {
            exposures_total: null,
            exposures_multiple: null,
            has_srm: null,
            has_bias_risk: null,
            ...serverProperties,
        }
    }
    return {
        exposures_total: getTotalExposures(exposures),
        // With "first seen" handling the exposure query gives each person their first variant and
        // counts no `$multiple`, so the number of people in several variants is unknown there.
        exposures_multiple:
            multipleVariantHandling === 'first_seen'
                ? null
                : Number(exposures.total_exposures?.[EXPERIMENT_VARIANT_MULTIPLE] || 0),
        has_srm: hasSampleRatioMismatch(exposures),
        has_bias_risk: exposures.bias_risk != null,
        ...serverProperties,
    }
}
