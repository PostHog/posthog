import { z } from 'zod'

import { dayjs } from 'lib/dayjs'
import { hogql } from 'lib/utils/hogql'

import type { RecordingOrder, RecordingsQuery } from '~/queries/schema/schema-general'

import { panelFiltersConfigShape, savedOverrideFilters } from '../../query/panelFilters'
import type { DataFrame } from '../../query/queryTypes'
import type { PanelSpec } from '../core/panelSpec'

export type RecordingsOrder = Extract<
    RecordingOrder,
    'start_time' | 'activity_score' | 'duration' | 'console_error_count'
>

export const DEFAULT_DATE_FROM = '-7d'
export const DEFAULT_LIMIT = 10
/** As v1's replay widget caps it. Clamped on use, not rejected, so tiles saved with more still load. */
export const MAX_LIMIT = 25

export const recordingsLimit = (limit: number | undefined): number => Math.min(limit ?? DEFAULT_LIMIT, MAX_LIMIT)
export const DEFAULT_ORDER: RecordingsOrder = 'start_time'

export const RECORDINGS_ORDERS: RecordingsOrder[] = ['start_time', 'activity_score', 'duration', 'console_error_count']

type PanelRecordingsQuery = Omit<RecordingsQuery, 'order'> & { order?: RecordingsOrder }

// The panel reads the kind, order and limit, so those are checked; PostHog checks the rest when it runs the query.
const recordingsQuery = z.custom<PanelRecordingsQuery>((value) => {
    if (typeof value !== 'object' || value === null || !('kind' in value) || value.kind !== 'RecordingsQuery') {
        return false
    }
    const { order, limit } = value as { order?: unknown; limit?: unknown }
    const knownOrder = order === undefined || RECORDINGS_ORDERS.some((known) => known === order)
    const validLimit = limit === undefined || (typeof limit === 'number' && Number.isInteger(limit) && limit > 0)
    return knownOrder && validLimit
})

export const sessionRecordingsConfigSchema = z.strictObject({ query: recordingsQuery, ...panelFiltersConfigShape })

export type SessionRecordingsConfig = z.infer<typeof sessionRecordingsConfigSchema>

/** One recording as the panel draws it. */
export type RecordingRow = {
    id: string
    person: string
    /** ISO 8601. */
    startTime: string
    durationSeconds: number
    clickCount: number
    keypressCount: number
    consoleErrorCount: number
    startUrl?: string
    ongoing: boolean
}

function columns(frames: DataFrame[]): (name: string) => unknown[] {
    const fields = new Map(frames[0]?.fields.map((field) => [field.name, field.values]) ?? [])
    return (name) => fields.get(name) ?? []
}

const count = (value: unknown): number => Number(value) || 0

/** The rows of a `RecordingsQuery` frame. A row without an id or a start time is left out. */
export function recordingRows(frames: DataFrame[]): RecordingRow[] {
    const column = columns(frames)
    const [ids, emails, distinctIds, starts, durations, clicks, keypresses, errors, urls, ongoing] = [
        'id',
        'email',
        'distinct_id',
        'start_time',
        'recording_duration',
        'click_count',
        'keypress_count',
        'console_error_count',
        'start_url',
        'ongoing',
    ].map(column)
    return ids.flatMap((id, index): RecordingRow[] => {
        const start = starts[index]
        if (typeof id !== 'string' || typeof start !== 'string') {
            return []
        }
        const person = [emails[index], distinctIds[index]].find((value) => typeof value === 'string' && value !== '')
        const url = urls[index]
        return [
            {
                id,
                person: typeof person === 'string' ? person : 'Anonymous',
                startTime: start,
                durationSeconds: count(durations[index]),
                clickCount: count(clicks[index]),
                keypressCount: count(keypresses[index]),
                consoleErrorCount: count(errors[index]),
                startUrl: typeof url === 'string' && url !== '' ? url : undefined,
                ongoing: ongoing[index] === true,
            },
        ]
    })
}

/** The event properties the recordings list draws as icons; mobile recordings use `$os_name`. */
const ICON_PROPERTIES = ['$geoip_country_code', '$browser', '$device_type', '$os', '$os_name']

/** Each recording's icon properties, read from its events. The time bounds only narrow the events scan. */
export function iconPropertiesQuery(rows: RecordingRow[]): string {
    const starts = rows.map((row) => row.startTime).sort()
    const selects = ICON_PROPERTIES.map((property) => `any(properties.${property}) AS ${property}`).join(', ')
    const from = dayjs(starts[0]).subtract(1, 'day')
    const to = dayjs(starts[starts.length - 1]).add(2, 'day')
    const ids = rows.map((row) => row.id)
    return hogql`SELECT $session_id AS session_id, ${hogql.raw(selects)} FROM events WHERE $session_id IN ${ids} AND timestamp >= ${from} AND timestamp <= ${to} GROUP BY session_id LIMIT ${rows.length}`
}

export function recordingIcons(frames: DataFrame[]): Map<string, Record<string, string>> {
    const column = columns(frames)
    const icons = new Map<string, Record<string, string>>()
    column('session_id').forEach((id, index) => {
        if (typeof id !== 'string') {
            return
        }
        const properties: Record<string, string> = {}
        for (const property of ICON_PROPERTIES) {
            const value = column(property)[index]
            if (typeof value === 'string' && value !== '') {
                properties[property] = value
            }
        }
        icons.set(id, properties)
    })
    return icons
}

export const sessionRecordingsSpec: PanelSpec<SessionRecordingsConfig, 'session_recordings'> = {
    type: 'session_recordings',
    size: { w: 12, h: 24, minW: 10, minH: 16 },
    configSchema: sessionRecordingsConfigSchema,
    allowedCustomizations: ['backgroundColor'],
    // A list of links to play means nothing in an image or on paper.
    showOnInteractiveOnly: () => true,
    refreshable: () => true,
    savedFilters: savedOverrideFilters,
}
