import type {
    ExperimentExposureHealthFindingCode,
    ExperimentExposureQueryResponse,
} from '~/queries/schema/schema-general'

import type {
    ExperimentHealthApi,
    ExperimentHealthCheckKeyEnumApi,
    ExperimentHealthFindingApi,
} from '../generated/api.schemas'
import type { ExperimentHealthFindingActionKind, ExperimentHealthFindingCode } from './experimentHealthFindingEvents'

/** A finding of the health panel, from the experiment read or from the exposure answer. */
export type HealthPanelFinding = Pick<
    ExperimentHealthFindingApi,
    'subcode' | 'reason' | 'severity' | 'title' | 'detail' | 'evidence'
> & {
    code: ExperimentHealthFindingCode
    actions: ExperimentHealthFindingActionKind[]
    /** The check that reported it. Missing on an exposure answer cached before the server added the field. */
    check?: ExperimentHealthCheckKeyEnumApi
}

const SEVERITY_ORDER: Record<HealthPanelFinding['severity'], number> = { critical: 0, warning: 1, info: 2 }

// The exposure checks whose warning says that the variants compare users who were not assigned the way the split says.
// They run on the exposure answer, apart from the experiment read, so the server's result checks can't step aside for
// them as they do for the checks of the experiment read. The MCP's `collectHealth` applies the same rule.
const BIAS_EXPOSURE_CHECKS: ReadonlySet<string> = new Set([
    'srm',
    'multiple_variants_share',
    'bias_risk_multiple_excluded',
    'unserved_variant_exposures',
] satisfies ExperimentExposureHealthFindingCode[])

export const QUESTIONED_RESULT_CHECKS: ReadonlySet<string> = new Set([
    'result_ready',
    'secondary_significance',
] satisfies ExperimentHealthCheckKeyEnumApi[])

/** The server's reason when a warning of the experiment read makes a result check step aside. */
export const RESULTS_QUESTIONED_REASON = 'A warning says that the results can be biased'

/** Whether a warning of the exposure answer says the results can be biased, so that no note offers to end the experiment. */
export function exposuresQuestionResults(exposures: ExperimentExposureQueryResponse | null | undefined): boolean {
    return (exposures?.health_findings ?? []).some(
        ({ code, severity }) => severity !== 'info' && BIAS_EXPOSURE_CHECKS.has(code)
    )
}

// The icons differ in shape and color only, so each says its severity in words too.
export const HEALTH_FINDING_SEVERITY_LABELS: Record<HealthPanelFinding['severity'], string> = {
    info: 'Note',
    warning: 'Warning',
    critical: 'Critical',
}

/**
 * The findings of the health panel, or null when the page shows no server findings: the reader does not
 * have the health findings flag, or the health request is pending or failed. The page then shows its
 * separate warnings instead of the panel.
 */
export function healthPanelFindings(
    health: ExperimentHealthApi | null,
    exposures: ExperimentExposureQueryResponse | null | undefined,
    isExperimentDraft: boolean
): HealthPanelFinding[] | null {
    if (!health) {
        return null
    }
    // A reset to draft keeps the previous exposure answer in the page, so a draft shows none of its findings.
    const exposureFindings = isExperimentDraft ? [] : (exposures?.health_findings ?? [])
    const experimentFindings = exposuresQuestionResults(exposures)
        ? health.findings.filter(({ code }) => !QUESTIONED_RESULT_CHECKS.has(code))
        : health.findings
    const experimentCodes = new Set<string>(experimentFindings.map((finding) => finding.code))
    // The sort is stable, so findings of one severity keep the order the server sent them in.
    return [...experimentFindings, ...exposureFindings.filter(({ code }) => !experimentCodes.has(code))].sort(
        (a, b) => SEVERITY_ORDER[a.severity] - SEVERITY_ORDER[b.severity]
    )
}

/** The findings the header chip counts. An info finding states a fact and needs no action, so it is no issue. */
export function healthIssues(findings: HealthPanelFinding[] | null): HealthPanelFinding[] {
    return findings?.filter(({ severity }) => severity !== 'info') ?? []
}

export function healthNotes(findings: HealthPanelFinding[] | null): HealthPanelFinding[] {
    return findings?.filter(({ severity }) => severity === 'info') ?? []
}
