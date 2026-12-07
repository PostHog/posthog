import type { App, McpUiHostCapabilities } from '@modelcontextprotocol/ext-apps'
import { ErrorCode } from '@modelcontextprotocol/sdk/types.js'

import {
    type HomeBriefingDays,
    type HomeHighlight,
    type HomeInsight,
    type HomeInsightSummary,
    type HomeMetric,
    homePeriodLabel,
} from '../../apps/home-data'
import { hasErrorCode } from '../../lib/tool-call-errors'
import { formatNumber, formatPercent } from '../utils'

export const GALLERY_LIMIT = 6

export type HomeSendMode = 'message' | 'copy'

export function homeSendMode(capabilities: McpUiHostCapabilities | undefined): HomeSendMode {
    return capabilities?.message ? 'message' : 'copy'
}

export type ChatDelivery = 'sent' | 'copied' | 'refused' | 'unconfirmed'

export async function copyText(text: string): Promise<boolean> {
    try {
        await navigator.clipboard.writeText(text)
        return true
    } catch {
        return false
    }
}

export async function sendToChat(
    app: Pick<App, 'sendMessage'> | null,
    text: string,
    copy: (text: string) => Promise<boolean> = copyText
): Promise<ChatDelivery> {
    const delivery = await messageChat(app, text)
    if (delivery !== 'refused') {
        return delivery
    }
    return (await copy(text)) ? 'copied' : 'refused'
}

async function messageChat(
    app: Pick<App, 'sendMessage'> | null,
    text: string
): Promise<Exclude<ChatDelivery, 'copied'>> {
    if (!app) {
        return 'refused'
    }
    try {
        const result = await app.sendMessage({ role: 'user', content: [{ type: 'text', text }] })
        return result.isError ? 'refused' : 'sent'
    } catch (error) {
        // The request can fail after the host already took the message, for example when the SDK stops waiting for
        // its answer. A host answers MethodNotFound only when it has nowhere to put the message, so that is a refusal.
        return hasErrorCode(error, ErrorCode.MethodNotFound) ? 'refused' : 'unconfirmed'
    }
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

function periodPhrase(days: HomeBriefingDays): string {
    return homePeriodLabel(days).toLowerCase()
}

export function briefMeMessage(projectId: number, days: HomeBriefingDays): string {
    return `Brief me on PostHog project ${projectId} (${periodPhrase(days)}). What changed compared with the previous period, and what should I look at first?`
}

export function askAboutMetricMessage(
    projectId: number,
    metric: Pick<HomeMetric, 'label'>,
    days: HomeBriefingDays
): string {
    return `What's driving ${metric.label.toLowerCase()} in PostHog project ${projectId} (${periodPhrase(days)}), compared with the previous period?`
}

// A highlight's value and detail hold page paths, sources and event names that anyone who visits the site can set.
// The title is a label that PostHog writes.
export function askAboutHighlightMessage(
    projectId: number,
    highlight: Pick<HomeHighlight, 'title'>,
    days: HomeBriefingDays
): string {
    return `PostHog home flagged "${highlight.title}" for project ${projectId} (${periodPhrase(days)}). What's behind it?`
}

export interface HomeStatus {
    text: string
    failed: boolean
}

export function askStatus(mode: HomeSendMode, delivery: ChatDelivery): HomeStatus {
    switch (delivery) {
        case 'sent':
            return { text: 'Sent. Check the chat.', failed: false }
        case 'copied':
            return {
                text:
                    mode === 'copy'
                        ? 'Copied. Paste it in the chat.'
                        : "Couldn't send that to the chat, so it's copied. Paste it in a chat.",
                failed: false,
            }
        case 'refused':
            return {
                text:
                    mode === 'copy'
                        ? "Couldn't copy that. The browser blocked it."
                        : "Couldn't send that to the chat. Try again.",
                failed: true,
            }
        case 'unconfirmed':
            return { text: "Check the chat. If the message isn't there, ask again.", failed: false }
    }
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
