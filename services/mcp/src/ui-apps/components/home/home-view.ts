import type { App, McpUiHostCapabilities } from '@modelcontextprotocol/ext-apps'
import { ErrorCode } from '@modelcontextprotocol/sdk/types.js'

import type {
    HomeBriefingDays,
    HomeData,
    HomeHighlight,
    HomeInsight,
    HomeInsightSummary,
    HomeMetric,
    HomeResult,
} from '../../apps/home-data'
import { formatNumber, formatPercent } from '../utils'

export const GALLERY_LIMIT = 6

export type HomeSendMode = 'message' | 'copy'

export function homeSendMode(capabilities: McpUiHostCapabilities | undefined): HomeSendMode {
    return capabilities?.message ? 'message' : 'copy'
}

export async function sendToChat(app: Pick<App, 'sendMessage'> | null, text: string): Promise<boolean> {
    const result = await app?.sendMessage({ role: 'user', content: [{ type: 'text', text }] }).catch(() => undefined)
    return result !== undefined && !result.isError
}

export interface InsightHeadline {
    value: string
    caption: string
    trend: number[] | null
}

export function insightHeadline(summary: HomeInsightSummary | null): InsightHeadline | null {
    switch (summary?.kind) {
        case 'trend':
            return {
                value: formatNumber(summary.total),
                caption: summary.label,
                trend: summary.values.length > 1 ? summary.values : null,
            }
        case 'number':
            return { value: formatNumber(summary.value), caption: summary.label, trend: null }
        case 'funnel':
            return {
                value: formatPercent(summary.conversion_rate),
                caption: `${summary.steps.length}-step conversion`,
                trend: null,
            }
        default:
            return null
    }
}

export function insightTitle(insight: Pick<HomeInsight, 'name'>): string {
    return insight.name || 'Untitled chart'
}

// Chart names come from users, and the message reaches the model as the user's own words.
export function askAboutInsightMessage(insight: Pick<HomeInsight, 'url'>): string {
    return `Tell me about this chart: ${insight.url}`
}

export function briefMeMessage(projectId: number, days: HomeBriefingDays): string {
    return `Brief me on PostHog project ${projectId}. What changed in the last ${days} days, and what should I look at first?`
}

export function askAboutMetricMessage(
    projectId: number,
    metric: Pick<HomeMetric, 'label'>,
    days: HomeBriefingDays
): string {
    return `What's driving ${metric.label.toLowerCase()} in PostHog project ${projectId} over the last ${days} days, compared with the ${days} days before?`
}

// A highlight's value and detail hold page paths, sources and event names that anyone who visits the site can set.
// The title is a label that PostHog writes.
export function askAboutHighlightMessage(
    projectId: number,
    highlight: Pick<HomeHighlight, 'title'>,
    days: HomeBriefingDays
): string {
    return `PostHog home flagged "${highlight.title}" for project ${projectId} over the last ${days} days. What's behind it?`
}

export interface HomeStatus {
    text: string
    failed: boolean
}

export function askStatus(mode: HomeSendMode, sent: boolean): HomeStatus {
    if (mode === 'message') {
        return sent
            ? { text: 'Sent. Check the chat.', failed: false }
            : { text: "Couldn't send that to the chat. Try again.", failed: true }
    }
    return sent
        ? { text: 'Copied. Paste it in the chat.', failed: false }
        : { text: "Couldn't copy that. The browser blocked it.", failed: true }
}

export function firstEventMessage(projectId: number): string {
    return `PostHog project ${projectId} received its first event. Show me what it captured.`
}

export interface HomeRetry {
    retrying: boolean
    onRetry: () => void
}

const RELATIVE_TIME = new Intl.RelativeTimeFormat('en', { numeric: 'always' })

const RELATIVE_UNITS: [Intl.RelativeTimeFormatUnit, number][] = [
    ['year', 365 * 24 * 60 * 60],
    ['month', 30 * 24 * 60 * 60],
    ['day', 24 * 60 * 60],
    ['hour', 60 * 60],
    ['minute', 60],
]

export function refreshedAgo(lastRefresh: string | null, now: number): string | null {
    const refreshedAt = lastRefresh ? Date.parse(lastRefresh) : NaN
    if (Number.isNaN(refreshedAt)) {
        return null
    }
    const seconds = (now - refreshedAt) / 1000
    for (const [unit, unitSeconds] of RELATIVE_UNITS) {
        if (seconds >= unitSeconds) {
            return `Refreshed ${RELATIVE_TIME.format(-Math.floor(seconds / unitSeconds), unit)}`
        }
    }
    return 'Refreshed just now'
}

export type HomeAnswer = { data: HomeResult | null; isError?: boolean | undefined } | { error: unknown }

export type HomeRefresh =
    | { state: 'loaded'; data: HomeData }
    | { state: 'unavailable' }
    | { state: 'failed' }
    | { state: 'unsupported' }

// A host without a `tools/call` handler for apps answers MethodNotFound, so asking again can never succeed.
function hostCannotCallTools(error: unknown): boolean {
    return typeof error === 'object' && error !== null && 'code' in error && error.code === ErrorCode.MethodNotFound
}

export function readHomeAnswer(answer: HomeAnswer): HomeRefresh {
    if ('error' in answer) {
        return hostCannotCallTools(answer.error) ? { state: 'unsupported' } : { state: 'failed' }
    }
    if (answer.isError || !answer.data) {
        return { state: 'failed' }
    }
    switch (answer.data.state) {
        case 'ready':
            return { state: 'loaded', data: answer.data }
        case 'unavailable':
            return { state: 'unavailable' }
        default:
            return { state: 'failed' }
    }
}
