import type { Schemas } from '@/api/generated'
import type { Context } from '@/tools/types'
import {
    type HomeBriefing,
    type HomeBriefingDays,
    type HomeHighlight,
    type HomeMetric,
    type HomePartError,
    homePeriodLabel,
} from '@/ui-apps/apps/home-data'

import {
    captureHomeError,
    finiteNumber,
    fractionalChange,
    homePartError,
    type HomeProject,
    projectApiPath,
    recover,
    runHogQL,
    startDeadline,
} from './home-data-api'

const BRIEFING_BUDGET_MS = 20 * 1000

const FAILED_MESSAGE = "PostHog couldn't load the briefing."
const TOO_SLOW_MESSAGE = 'The briefing took too long to load.'

const HIGHLIGHT_KINDS: Record<string, HomeHighlight['kind']> = {
    milestone: 'milestone',
    rising_page: 'rising',
    top_source: 'source',
}

const DURATION_PART = /(\d+)\s*([hms])/g
const SECONDS_PER_UNIT: Record<string, number> = { h: 3600, m: 60, s: 1 }

// These windows match the recap, which counts whole days in the project timezone and leaves out the day in progress.
const PERIOD_START = 'toStartOfDay(now()) - toIntervalDay({days})'
const PERIOD_FILTER = `timestamp >= toStartOfDay(now()) - toIntervalDay({comparison_days}) AND timestamp < toStartOfDay(now()) AND {filters}`

const PRODUCT_TOTALS_QUERY = `SELECT
    uniqIf(person_id, timestamp >= ${PERIOD_START}),
    uniqIf(person_id, timestamp < ${PERIOD_START}),
    countIf(timestamp >= ${PERIOD_START}),
    countIf(timestamp < ${PERIOD_START}),
    uniqIf(properties.$session_id, timestamp >= ${PERIOD_START}),
    uniqIf(properties.$session_id, timestamp < ${PERIOD_START})
FROM events
WHERE ${PERIOD_FILTER}`

const PRODUCT_DAILY_QUERY = `SELECT dateDiff('day', toStartOfDay(timestamp), toStartOfDay(now())) AS days_ago, uniq(person_id), count()
FROM events
WHERE timestamp >= ${PERIOD_START} AND timestamp < toStartOfDay(now()) AND {filters}
GROUP BY days_ago`

const TOP_EVENTS_QUERY = `SELECT event, countIf(timestamp >= ${PERIOD_START}) AS current_count, countIf(timestamp < ${PERIOD_START}) AS previous_count
FROM events
WHERE ${PERIOD_FILTER} AND NOT startsWith(event, '$')
GROUP BY event
HAVING current_count > 0
ORDER BY current_count DESC
LIMIT 3`

interface BriefingRequest {
    project_id: number
    days: HomeBriefingDays
}

interface WebSeries {
    visitors: number[]
    pageviews: number[]
}

interface TrendsSeries {
    data?: unknown
}

export async function loadBriefing(
    context: Context,
    request: BriefingRequest,
    project: Promise<HomeProject | null>
): Promise<HomeBriefing | HomePartError> {
    const deadline = startDeadline(BRIEFING_BUDGET_MS)
    try {
        return await buildBriefing(context, request, project, deadline.signal)
    } catch (error) {
        captureHomeError(context, 'briefing', error)
        return homePartError('briefing', deadline.expired() ? TOO_SLOW_MESSAGE : FAILED_MESSAGE)
    } finally {
        deadline.clear()
    }
}

async function buildBriefing(
    context: Context,
    request: BriefingRequest,
    project: Promise<HomeProject | null>,
    signal: AbortSignal
): Promise<HomeBriefing> {
    const filterTestAccounts = project.then((fields) => fields?.test_account_filters_default_checked === true)
    const [recap, series] = await Promise.all([
        readRecap(context, request, signal),
        filterTestAccounts
            .then((filter) => readWebSeries(context, request, filter, signal))
            .catch(recover(context, 'briefing', null)),
    ])
    const baseUrl = context.api.getProjectBaseUrl(String(request.project_id))
    if (recap?.metadata.data_status === 'ok') {
        return webBriefing(recap, series, request.days, baseUrl)
    }
    return productBriefing(context, request, await filterTestAccounts, baseUrl, signal)
}

// The product briefing stands in whenever the recap can't answer, so one failing endpoint doesn't leave the page
// without key numbers.
async function readRecap(
    context: Context,
    { project_id, days }: BriefingRequest,
    signal: AbortSignal
): Promise<Schemas.WebAnalyticsRecapResponse | null> {
    try {
        return await context.api.request<Schemas.WebAnalyticsRecapResponse>({
            method: 'GET',
            path: projectApiPath(project_id, 'web_analytics/recap/'),
            query: { days, compare: true },
            timeoutMs: BRIEFING_BUDGET_MS,
            signal,
        })
    } catch (error) {
        if (signal.aborted) {
            throw error
        }
        captureHomeError(context, 'briefing', error)
        return null
    }
}

async function readWebSeries(
    context: Context,
    { project_id, days }: BriefingRequest,
    filterTestAccounts: boolean,
    signal: AbortSignal
): Promise<WebSeries> {
    const response = await context.api.request<{ results?: TrendsSeries[] }>({
        method: 'POST',
        path: projectApiPath(project_id, 'query/'),
        body: {
            query: {
                kind: 'TrendsQuery',
                series: [
                    { kind: 'EventsNode', event: '$pageview', math: 'dau' },
                    { kind: 'EventsNode', event: '$pageview', math: 'total' },
                ],
                interval: 'day',
                dateRange: { date_from: `-${days}d`, excludeIncompletePeriods: true },
                filterTestAccounts,
            },
            refresh: 'blocking',
        },
        idempotent: true,
        timeoutMs: BRIEFING_BUDGET_MS,
        signal,
    })
    const [visitors, pageviews] = Array.isArray(response.results) ? response.results : []
    return { visitors: dailyValues(visitors?.data, days), pageviews: dailyValues(pageviews?.data, days) }
}

function dailyValues(data: unknown, days: number): number[] {
    return Array.isArray(data) ? data.slice(-days).map(finiteNumber) : []
}

function webBriefing(
    recap: Schemas.WebAnalyticsRecapResponse,
    series: WebSeries | null,
    days: HomeBriefingDays,
    baseUrl: string
): HomeBriefing {
    const url = `${baseUrl}/web`
    const bounceRate = recap.bounce_rate
    return {
        part: 'briefing',
        state: 'ready',
        kind: 'web',
        days,
        period_label: homePeriodLabel(days),
        metrics: [
            metric('visitors', 'Visitors', recap.visitors.current, recap.visitors.previous, {
                series: series?.visitors,
            }),
            metric('pageviews', 'Page views', recap.pageviews.current, recap.pageviews.previous, {
                series: series?.pageviews,
            }),
            metric('sessions', 'Sessions', recap.sessions.current, recap.sessions.previous),
            metric(
                'avg_session_duration',
                'Session duration',
                durationSeconds(recap.avg_session_duration.current),
                durationSeconds(recap.avg_session_duration.previous),
                { format: 'duration' }
            ),
            // The recap reports bounce rate in percent. The page takes a fraction for every percent metric.
            metric(
                'bounce_rate',
                'Bounce rate',
                percentToFraction(bounceRate.current),
                percentToFraction(bounceRate.previous),
                { format: 'percent', higherIsBetter: false }
            ),
        ],
        highlights: recap.highlights.map((highlight) => ({
            id: highlight.id,
            kind: HIGHLIGHT_KINDS[highlight.id] ?? 'other',
            title: highlight.title,
            value: highlight.value,
            detail: webHighlightDetail(highlight, recap.top_pages),
            url,
        })),
        url,
    }
}

async function productBriefing(
    context: Context,
    { project_id, days }: BriefingRequest,
    filterTestAccounts: boolean,
    baseUrl: string,
    signal: AbortSignal
): Promise<HomeBriefing> {
    const options = {
        refresh: 'blocking' as const,
        signal,
        timeoutMs: BRIEFING_BUDGET_MS,
        filters: { filterTestAccounts },
    }
    const values = { days, comparison_days: days * 2 }
    // The totals are the briefing. Without the daily counts the metrics have no sparkline, and without the top events
    // the briefing has no highlights.
    const [[totals = []], dailyRows, topEvents] = await Promise.all([
        runHogQL(context, project_id, PRODUCT_TOTALS_QUERY, values, options),
        runHogQL(context, project_id, PRODUCT_DAILY_QUERY, values, options).catch(recover(context, 'briefing', null)),
        runHogQL(context, project_id, TOP_EVENTS_QUERY, values, options).catch(
            recover<unknown[][]>(context, 'briefing', [])
        ),
    ])
    const [users, previousUsers, events, previousEvents, sessions, previousSessions] = totals.map(finiteNumber)
    const daily = dailyRows ? dailySeries(dailyRows, days) : null
    const metrics = [
        metric('active_users', 'Active users', users, previousUsers, { series: daily?.activeUsers }),
        metric('events', 'Events', events, previousEvents, { series: daily?.events }),
    ]
    if (finiteNumber(sessions) > 0 || finiteNumber(previousSessions) > 0) {
        metrics.push(metric('sessions', 'Sessions', sessions, previousSessions))
    }
    const url = `${baseUrl}/activity/events`
    return {
        part: 'briefing',
        state: 'ready',
        kind: 'product',
        days,
        period_label: homePeriodLabel(days),
        metrics,
        highlights: topEvents.flatMap(([event, current, previous], index) =>
            typeof event === 'string' ? [eventHighlight(event, current, previous, index, url)] : []
        ),
        url,
    }
}

function dailySeries(rows: unknown[][], days: number): { activeUsers: number[]; events: number[] } {
    const activeUsers = Array.from({ length: days }, () => 0)
    const events = Array.from({ length: days }, () => 0)
    for (const [daysAgo, dailyUsers, dailyEvents] of rows) {
        const index = days - finiteNumber(daysAgo)
        if (index >= 0 && index < days) {
            activeUsers[index] = finiteNumber(dailyUsers)
            events[index] = finiteNumber(dailyEvents)
        }
    }
    return { activeUsers, events }
}

function metric(
    key: string,
    label: string,
    value: unknown,
    previous: unknown,
    {
        format = 'number',
        higherIsBetter = true,
        series = [],
    }: { format?: HomeMetric['format']; higherIsBetter?: boolean; series?: number[] | undefined } = {}
): HomeMetric {
    const current = typeof value === 'number' && Number.isFinite(value) ? value : null
    // The recap reports a previous period with no data as null, and these counts report it as 0.
    const prior = typeof previous === 'number' && Number.isFinite(previous) && previous > 0 ? previous : null
    return {
        key,
        label,
        value: current,
        previous: prior,
        change: fractionalChange(current, prior),
        format,
        higher_is_better: higherIsBetter,
        series,
    }
}

function percentToFraction(percent: number | null): number | null {
    return typeof percent === 'number' ? percent / 100 : null
}

function durationSeconds(duration: string | null): number | null {
    if (typeof duration !== 'string') {
        return null
    }
    let seconds = 0
    for (const [, amount, unit] of duration.matchAll(DURATION_PART)) {
        seconds += Number(amount) * (SECONDS_PER_UNIT[unit!] ?? 0)
    }
    return seconds
}

// The recap writes the milestone and rising page details for a weekly digest, with "this week" and "week over week".
// The briefing period runs from 1 to 90 days, so the briefing writes those two details itself.
function webHighlightDetail(highlight: Schemas.RecapHighlight, topPages: Schemas.TopPage[]): string | null {
    switch (highlight.id) {
        case 'milestone':
            return null
        case 'rising_page': {
            const changes = topPages.flatMap((page) =>
                page.path === highlight.value && page.change ? [signedChange(page.change)] : []
            )
            return changes.length ? `Visitors ${changePhrase(Math.max(...changes))} the previous period.` : null
        }
        default:
            return highlight.detail || null
    }
}

function signedChange({ percent, direction }: Schemas.WoWChange): number {
    return ((direction === 'Down' ? -1 : 1) * percent) / 100
}

function eventHighlight(event: string, current: unknown, previous: unknown, index: number, url: string): HomeHighlight {
    const count = finiteNumber(current)
    const change = fractionalChange(count, finiteNumber(previous))
    const total = `${count.toLocaleString('en-US')} ${count === 1 ? 'time' : 'times'}`
    return {
        id: `top_event_${index + 1}`,
        kind: 'other',
        title: 'Top event',
        value: event,
        detail: change === null ? `${total}.` : `${total}, ${changePhrase(change)} the previous period.`,
        url,
    }
}

function changePhrase(change: number): string {
    const percent = Math.round(Math.abs(change) * 100)
    if (percent === 0) {
        return 'about the same as'
    }
    return `${change > 0 ? 'up' : 'down'} ${percent}% from`
}
