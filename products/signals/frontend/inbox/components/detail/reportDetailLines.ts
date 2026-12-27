import type { SignalReportCheckApi } from 'products/signals/frontend/generated/api.schemas'

import { ACTIONABILITY_LABEL } from '../../filterOptions'
import type { SignalReport, SignalReportActionability } from '../../types'
import type { RunVariant } from '../cards/runStatusVariant'
import type { QuillDetailLine } from './QuillDetailSection'

const RUN_VARIANT_PHRASES: Record<RunVariant, string> = {
    live: 'In progress',
    queued: 'Queued',
    failed: 'Failed',
    completed: 'Finished',
}

export interface ReportRunLineEntry {
    variant: RunVariant
    /** When the task's latest run was created. A task with no run timestamp counts as the oldest. */
    latestRunAt: string | null | undefined
}

/** What the closed Runs line says, about the run that started last. */
export function reportRunsLine(runs: ReportRunLineEntry[]): string {
    const count = `${runs.length} ${runs.length === 1 ? 'run' : 'runs'}`
    if (runs.length === 0) {
        return count
    }
    const startedAt = (run: ReportRunLineEntry): number => Date.parse(run.latestRunAt ?? '') || -Infinity
    const newest = runs.reduce((best, run) => (startedAt(run) > startedAt(best) ? run : best))
    const latest = RUN_VARIANT_PHRASES[newest.variant]
    return runs.length === 1 ? `${count} · ${latest}` : `${count} · The last one: ${latest.toLowerCase()}`
}

export function reportActionabilityLabel(value: string): string {
    return ACTIONABILITY_LABEL[value as SignalReportActionability] ?? value
}

type DecidedReport = Pick<SignalReport, 'repo_slug' | 'actionability' | 'already_addressed'>

export function hasReportAgentDecisions(report: DecidedReport): boolean {
    return !!(report.repo_slug || report.actionability || typeof report.already_addressed === 'boolean')
}

/** The agent's decisions in row order, as the closed Agent decisions line lists them. */
export function reportAgentDecisionValues(report: DecidedReport): string[] {
    return [
        report.repo_slug,
        report.actionability && reportActionabilityLabel(report.actionability),
        report.already_addressed ? 'Already addressed' : null,
    ].filter((value): value is string => !!value)
}

// The Measure stage lists the checks above this line, so the line is named for what it adds.
const CHECKS_LINE_NAME = 'Check details'

/** What the closed Follow-up checks line says. A failed check shows here, so nobody has to open the line to find it. */
export function reportChecksLine(checks: SignalReportCheckApi[], meta: string): QuillDetailLine {
    const failed = checks.filter((check) => check.status === 'failed').length
    if (failed > 0) {
        return { name: CHECKS_LINE_NAME, text: `${failed} of ${checks.length} failed`, tone: 'risk' }
    }
    const [, state] = meta.split(' · ')
    const count = `${checks.length} ${checks.length === 1 ? 'check' : 'checks'}`
    return {
        name: CHECKS_LINE_NAME,
        text: state ? `${count} · ${state.charAt(0).toUpperCase()}${state.slice(1)}` : count,
    }
}
