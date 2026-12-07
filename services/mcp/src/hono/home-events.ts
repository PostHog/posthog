import type { Context } from '@/tools/types'
import type { HomeEvent, HomeEvents, HomePartError } from '@/ui-apps/apps/home-data'

import { captureHomeError, homePartError, runHogQL, startDeadline, textOrNull } from './home-data-api'
import type { HomeRevisions } from './home-revision'

const EVENTS_LIMIT = 20
const EVENTS_BUDGET_MS = 10 * 1000
const RECENT_DAYS = 1
const QUIET_PROJECT_DAYS = 30
// Events can reach PostHog after newer events, for example when a mobile app sends a batch late. A poll reads again
// from this long before the newest event the page holds, and the page drops the events it already holds.
const LATE_EVENT_MS = 5 * 60 * 1000

const FAILED_MESSAGE = "PostHog couldn't load recent events."

const EVENT_COLUMNS = `uuid, event, timestamp, distinct_id, properties.$current_url, properties.$browser, properties.$os,
    properties.$geoip_city_name, properties.$geoip_country_code`

const LATEST_EVENTS_QUERY = `SELECT ${EVENT_COLUMNS}
FROM events
WHERE timestamp > now() - toIntervalDay({days})
ORDER BY timestamp DESC
LIMIT ${EVENTS_LIMIT}`

const EVENTS_AFTER_QUERY = `SELECT ${EVENT_COLUMNS}
FROM events
WHERE timestamp > now() - toIntervalDay({days}) AND timestamp > toDateTime({after})
ORDER BY timestamp DESC
LIMIT ${EVENTS_LIMIT}`

interface EventsRequest {
    project_id: number
    after: string | null
}

export async function loadEvents(
    context: Context,
    { project_id, after }: EventsRequest,
    revisions?: HomeRevisions
): Promise<HomeEvents | HomePartError> {
    const deadline = startDeadline(EVENTS_BUDGET_MS)
    // The page polls with the newest timestamp it holds, so a cached result would hide the events it polls for.
    const options = { refresh: 'force_blocking' as const, signal: deadline.signal, timeoutMs: EVENTS_BUDGET_MS }
    const rev = readRevision(context, project_id, revisions)
    try {
        let rows =
            after === null
                ? await runHogQL(context, project_id, LATEST_EVENTS_QUERY, { days: RECENT_DAYS }, options)
                : await runHogQL(
                      context,
                      project_id,
                      EVENTS_AFTER_QUERY,
                      { days: RECENT_DAYS, after: lateEventsStart(after) },
                      options
                  )
        if (rows.length === 0 && after === null) {
            rows = await runHogQL(context, project_id, LATEST_EVENTS_QUERY, { days: QUIET_PROJECT_DAYS }, options)
        }
        return {
            part: 'events',
            state: 'ready',
            events: rows.flatMap(toHomeEvent),
            url: `${context.api.getProjectBaseUrl(String(project_id))}/activity/live`,
            rev: await rev,
        }
    } catch (error) {
        captureHomeError(context, 'events', error)
        return homePartError('events', FAILED_MESSAGE)
    } finally {
        deadline.clear()
    }
}

async function readRevision(
    context: Context,
    projectId: number,
    revisions: HomeRevisions | undefined
): Promise<number> {
    try {
        return (await revisions?.read(context, projectId)) ?? 0
    } catch (error) {
        captureHomeError(context, 'events', error)
        return 0
    }
}

function lateEventsStart(after: string): string {
    return new Date(Date.parse(after) - LATE_EVENT_MS).toISOString()
}

function toHomeEvent([
    uuid,
    event,
    timestamp,
    distinctId,
    url,
    browser,
    os,
    city,
    countryCode,
]: unknown[]): HomeEvent[] {
    if (typeof uuid !== 'string' || typeof event !== 'string' || typeof timestamp !== 'string') {
        return []
    }
    return [
        {
            uuid,
            event,
            timestamp,
            distinct_id: typeof distinctId === 'string' ? distinctId : '',
            url: textOrNull(url),
            browser: textOrNull(browser),
            os: textOrNull(os),
            city: textOrNull(city),
            country_code: textOrNull(countryCode),
        },
    ]
}
