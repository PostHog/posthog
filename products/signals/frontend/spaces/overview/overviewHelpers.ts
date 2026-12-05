import { ApiError } from 'lib/api-error'

import { isDataVisualizationNode, isInsightVizNode } from '~/queries/schema/node-guards'
import type { DataVisualizationNode, InsightVizNode, Node } from '~/queries/schema/schema-general'
import { isSavedInsightNode } from '~/queries/utils'
import { ChartDisplayType } from '~/types'

import {
    type PatchedSpaceGoalUpdateApi,
    type SignalReportListApi,
    type SpaceGoalApi,
    type SpaceGoalCreateApi,
    type SpaceSpecApi,
    SpaceSpecProposerKindEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { isGraphicalSqlNode } from '../../inbox/utils/reportChartQuery'
import { reportFactStatus } from '../../inbox/utils/reportFacts'
import { parseSpaceApiError } from '../spaceErrors'

export const MAX_GOALS_PER_SPACE = 10
export const MAX_GOAL_TEXT_LENGTH = 500
export const RECENT_REPORTS_LIMIT = 5
export const NEEDS_YOU_ITEMS_LIMIT = 10

export type GoalErrorField = 'text' | 'insight_short_id'

export interface ParsedGoalApiError {
    field: GoalErrorField | null
    code: string | null
    status: number | null
    message: string
}

export interface OverviewLoadError {
    status: number | null
}

export function extractLoadError(error: unknown): OverviewLoadError {
    if (error instanceof ApiError) {
        return { status: error.status ?? null }
    }
    const status = (error as { status?: unknown } | null)?.status
    return { status: typeof status === 'number' ? status : null }
}

export function isForbiddenLoadError(error: OverviewLoadError | null): boolean {
    return error?.status === 403
}

export function parseNextOffset(nextUrl: string | null | undefined, fallbackOffset: number): number {
    if (nextUrl) {
        try {
            const url = new URL(nextUrl, 'http://localhost')
            const rawOffset = url.searchParams.get('offset')
            if (rawOffset !== null) {
                const parsed = Number.parseInt(rawOffset, 10)
                if (Number.isFinite(parsed) && parsed >= 0) {
                    return parsed
                }
            }
        } catch {
            // Fall back to loaded item count when next is not a parseable URL.
        }
    }
    return fallbackOffset
}

export function mergeById<T extends { id: string }>(existing: readonly T[], incoming: readonly T[]): T[] {
    const seen = new Set(existing.map((item) => item.id))
    const merged = [...existing]
    for (const item of incoming) {
        if (!seen.has(item.id)) {
            seen.add(item.id)
            merged.push(item)
        }
    }
    return merged
}

export function parseGoalApiError(error: unknown, fallbackMessage: string): ParsedGoalApiError {
    const parsed = parseSpaceApiError(error, fallbackMessage)
    const apiError = error instanceof ApiError ? error : null
    const rawAttr =
        apiError?.attr ??
        (error as { attr?: unknown; data?: { attr?: unknown } } | null)?.attr ??
        (error as { data?: { attr?: unknown } } | null)?.data?.attr
    const field: GoalErrorField | null = rawAttr === 'text' || rawAttr === 'insight_short_id' ? rawAttr : null
    return {
        field,
        code: parsed.code,
        status: parsed.status,
        message: parsed.message,
    }
}

export function validateGoalTextLocal(rawText: string): string | null {
    const trimmed = rawText.trim()
    if (!trimmed) {
        return 'Describe what this space is trying to achieve.'
    }
    if (trimmed.length > MAX_GOAL_TEXT_LENGTH) {
        return `Use ${MAX_GOAL_TEXT_LENGTH} characters or fewer.`
    }
    return null
}

export function buildCreateGoalPayload(text: string, insightShortId: string | null): SpaceGoalCreateApi {
    const trimmed = text.trim()
    return insightShortId ? { text: trimmed, insight_short_id: insightShortId } : { text: trimmed }
}

export function buildUpdateGoalPayload(
    text: string,
    initialText: string,
    insightShortId: string | null,
    initialInsightShortId: string | null
): PatchedSpaceGoalUpdateApi | null {
    const payload: PatchedSpaceGoalUpdateApi = {}
    const trimmedText = text.trim()
    if (trimmedText !== initialText.trim()) {
        payload.text = trimmedText
    }
    // Omit insight_short_id when unchanged so editing text never clears a restricted insight that arrived as null.
    if (insightShortId !== initialInsightShortId) {
        payload.insight_short_id = insightShortId
    }
    return Object.keys(payload).length > 0 ? payload : null
}

export function sortSpaceGoals(goals: readonly SpaceGoalApi[]): SpaceGoalApi[] {
    return [...goals].sort((a, b) => a.position - b.position)
}

export type OverviewBadgeVariant = 'default' | 'info' | 'warning' | 'destructive' | 'success' | 'completed'

export function reportPriorityBadgeVariant(priority: string | null | undefined): OverviewBadgeVariant {
    switch (priority) {
        case 'P0':
            return 'destructive'
        case 'P1':
            return 'warning'
        case 'P2':
            return 'info'
        default:
            return 'default'
    }
}

export function overviewReportTitle(report: Pick<SignalReportListApi, 'title'>): string {
    const trimmed = report.title?.trim()
    return trimmed && trimmed.length > 0 ? trimmed : 'Untitled report'
}

export function overviewReportStatusText(report: SignalReportListApi): string {
    return reportFactStatus({
        status: report.status as Parameters<typeof reportFactStatus>[0]['status'],
        suppression_source: report.suppression_source,
        implementation_in_flight: report.implementation_in_flight,
        pull_requests: report.pull_requests,
        implementation_pr_url: report.implementation_pr_url,
        implementation_pr_state: report.implementation_pr_state,
        implementation_pr_merged: report.implementation_pr_merged,
    })
}

export function formatSpecProposerLabel(spec: Pick<SpaceSpecApi, 'proposed_by'>): string {
    const { kind, name } = spec.proposed_by
    const trimmed = name.trim()
    if (!trimmed) {
        return kind === SpaceSpecProposerKindEnumApi.Scout ? 'Proposed by a scout' : 'Proposed by a teammate'
    }
    return `Proposed by ${trimmed}`
}

export function formatEvidenceCountLabel(count: number): string {
    return `${count} ${count === 1 ? 'report' : 'reports'}`
}

export type GoalChartSize = 'small' | 'medium' | 'large'

const GOAL_CHART_HEIGHT_CLASSES: Record<GoalChartSize, string> = {
    small: 'h-36',
    medium: 'h-64',
    large: 'h-80',
}

const GOAL_CHART_MAX_HEIGHT_CLASSES: Record<GoalChartSize, string> = {
    small: 'max-h-36',
    medium: 'max-h-64',
    large: 'max-h-80',
}

export function inferGoalChartSize(query: Node): GoalChartSize {
    if (!isInsightVizNode(query)) {
        if (
            isDataVisualizationNode(query) &&
            (query as DataVisualizationNode).display === ChartDisplayType.BoldNumber
        ) {
            return 'small'
        }
        return 'medium'
    }
    const source = (query as InsightVizNode).source as Record<string, any> | undefined
    if (source?.kind === 'RetentionQuery' || source?.kind === 'PathsQuery') {
        return 'large'
    }
    const display = source?.trendsFilter?.display ?? source?.stickinessFilter?.display
    if (display === ChartDisplayType.BoldNumber) {
        return 'small'
    }
    if (display === ChartDisplayType.WorldMap) {
        return 'large'
    }
    return 'medium'
}

export function goalChartContainerClassName(query: Node): string {
    const size = inferGoalChartSize(query)
    const isSelfSizing = !(isInsightVizNode(query) || isSavedInsightNode(query) || isGraphicalSqlNode(query))
    const heightClass = isSelfSizing ? GOAL_CHART_MAX_HEIGHT_CLASSES[size] : GOAL_CHART_HEIGHT_CLASSES[size]
    return `flex flex-col overflow-y-auto ${heightClass}`
}
