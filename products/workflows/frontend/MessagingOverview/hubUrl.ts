import { dayjs } from 'lib/dayjs'
import { isUUIDLike } from 'lib/utils/guards'

import { FacetFilter, parseFacetQuery, serializeFacetQuery } from './search/facetQuery'
import { FACETS_BY_TABLE, MESSAGE_FACETS, SavedViewTable } from './search/facets'

export const HUB_SECTIONS = [
    'overview',
    'messages',
    'activity',
    'audience',
    'calendar',
    'templates',
    'health',
    'channels',
    'settings',
] as const
export type HubSection = (typeof HUB_SECTIONS)[number]

export const HUB_RANGES = ['24h', '7d', '30d', '90d'] as const
export type HubRange = (typeof HUB_RANGES)[number]

export const AUDIENCE_SUBS = ['recipients', 'engagement', 'topics', 'suppression'] as const
export type AudienceSub = (typeof AUDIENCE_SUBS)[number]

/** Scenes embedded in the drawer write their own params, such as `tab` or `step`, so the hub never reuses those names. */
export const HUB_URL_KEYS = ['section', 'sub', 'range', 'mq', 'ms', 'mview', 'aq', 'as', 'aview', 'peek'] as const
type HubUrlKey = (typeof HUB_URL_KEYS)[number]

export const DEFAULT_RANGE: HubRange = '7d'
export const MESSAGES_PAGE_SIZE = 25
export const ACTIVITY_PAGE_SIZE = 50
export const MAX_OFFSET = 10_000
const MAX_QUERY_LENGTH = 500

export interface HubUrlState {
    section: HubSection
    sub: AudienceSub | null
    range: HubRange
    messagesQuery: string
    messagesStart: number
    messagesView: string | null
    activityQuery: string
    activityStart: number
    activityView: string | null
}

export const DEFAULT_HUB_STATE: HubUrlState = {
    section: 'overview',
    sub: null,
    range: DEFAULT_RANGE,
    messagesQuery: '',
    messagesStart: 0,
    messagesView: null,
    activityQuery: '',
    activityStart: 0,
    activityView: null,
}

function oneOf<T extends string>(values: readonly T[], value: unknown): T | null {
    return values.find((candidate) => candidate === value) ?? null
}

function linkableQuery(query: unknown, table: SavedViewTable, maxLength: number = MAX_QUERY_LENGTH): string {
    if (typeof query !== 'string') {
        return ''
    }
    const kept: FacetFilter[] = []
    const { filters } = parseFacetQuery(query, FACETS_BY_TABLE[table])
    for (const filter of filters.filter(PERSISTABLE_FILTER[table])) {
        if (serializeFacetQuery({ filters: [...kept, filter], text: '' }).length > maxLength) {
            break
        }
        kept.push(filter)
    }
    return serializeFacetQuery({ filters: kept, text: '' })
}

function isPersistableMessageFilter(filter: FacetFilter): boolean {
    if (filter.key === 'owner') {
        return isUUIDLike(filter.value)
    }
    return MESSAGE_FACETS.some((facet) => facet.key === filter.key && facet.strict)
}

function isPersistableActivityFilter(filter: FacetFilter): boolean {
    return filter.key !== 'message' || isUUIDLike(filter.value)
}

const PERSISTABLE_FILTER: Record<SavedViewTable, (filter: FacetFilter) => boolean> = {
    messages: isPersistableMessageFilter,
    activity: isPersistableActivityFilter,
}

/**
 * The part of a Messages search that may leave the page: its type, channel and status filters, and owners resolved to
 * an id. Tags, typed owners and typed words can name customers or people, so they stay in memory and never reach the
 * URL, which analytics and replays record.
 */
export function persistableMessagesQuery(query: unknown): string {
    return linkableQuery(query, 'messages')
}

/**
 * The part of an Activity search that may leave the page: its status, clicked and message filters, with a message id
 * that is a real id. Typed words search recipient addresses, so they stay in memory and never reach the URL or a
 * saved view, which analytics and replays record.
 */
export function persistableActivityQuery(query: unknown): string {
    return linkableQuery(query, 'activity')
}

export function linkDropsFilters(query: string, table: SavedViewTable): boolean {
    return linkableQuery(query, table) !== linkableQuery(query, table, Infinity)
}

export function pageStart(value: unknown, pageSize: number): number {
    const number = typeof value === 'number' ? value : typeof value === 'string' ? Number(value) : 0
    if (!Number.isSafeInteger(number) || number <= 0 || number > MAX_OFFSET) {
        return 0
    }
    return number - (number % pageSize)
}

export function canPageForward(start: number, pageSize: number): boolean {
    return start + pageSize <= MAX_OFFSET
}

function viewId(value: unknown): string | null {
    return typeof value === 'string' && /^[\w-]{1,64}$/.test(value) ? value : null
}

export function hubStateFromSearchParams(searchParams: Record<string, unknown>): HubUrlState {
    const section = oneOf(HUB_SECTIONS, searchParams.section) ?? DEFAULT_HUB_STATE.section
    return {
        section,
        sub: section === 'audience' ? oneOf(AUDIENCE_SUBS, searchParams.sub) : null,
        range: oneOf(HUB_RANGES, searchParams.range) ?? DEFAULT_RANGE,
        messagesQuery: persistableMessagesQuery(searchParams.mq),
        messagesStart: pageStart(searchParams.ms, MESSAGES_PAGE_SIZE),
        messagesView: viewId(searchParams.mview),
        activityQuery: persistableActivityQuery(searchParams.aq),
        activityStart: pageStart(searchParams.as, ACTIVITY_PAGE_SIZE),
        activityView: viewId(searchParams.aview),
    }
}

/** The hub's own params for a state, with defaults left out so a plain visit keeps a plain URL. */
export function hubSearchParams(state: HubUrlState): Partial<Record<HubUrlKey, string | number>> {
    const params: Partial<Record<HubUrlKey, string | number>> = {}
    if (state.section !== DEFAULT_HUB_STATE.section) {
        params.section = state.section
    }
    if (state.section === 'audience' && state.sub) {
        params.sub = state.sub
    }
    if (state.range !== DEFAULT_RANGE) {
        params.range = state.range
    }
    const messagesQuery = persistableMessagesQuery(state.messagesQuery)
    if (messagesQuery) {
        params.mq = messagesQuery
    }
    if (state.messagesStart > 0) {
        params.ms = state.messagesStart
    }
    if (state.messagesView) {
        params.mview = state.messagesView
    }
    const activityQuery = persistableActivityQuery(state.activityQuery)
    if (activityQuery) {
        params.aq = activityQuery
    }
    if (state.activityStart > 0) {
        params.as = state.activityStart
    }
    if (state.activityView) {
        params.aview = state.activityView
    }
    return params
}

/**
 * Reads the URL against the current state, keeping the search words the URL leaves out on purpose. They stay only
 * while the URL names the same saved view, because two views can differ only by filters a link leaves out.
 */
export function mergeHubStateFromUrl(fromUrl: HubUrlState, current: HubUrlState): HubUrlState {
    return {
        ...fromUrl,
        messagesQuery:
            fromUrl.messagesView === current.messagesView &&
            fromUrl.messagesQuery === persistableMessagesQuery(current.messagesQuery)
                ? current.messagesQuery
                : fromUrl.messagesQuery,
        activityQuery:
            fromUrl.activityView === current.activityView &&
            fromUrl.activityQuery === persistableActivityQuery(current.activityQuery)
                ? current.activityQuery
                : fromUrl.activityQuery,
    }
}

export function isHubUrlKey(key: string): key is HubUrlKey {
    return (HUB_URL_KEYS as readonly string[]).includes(key)
}

/** The params of a link whose searches hold more than a link may keep, with those searches cut down, or null when it is safe. */
export function canonicalSearchParams(searchParams: Record<string, unknown>): Record<string, unknown> | null {
    const mq = persistableMessagesQuery(searchParams.mq)
    const aq = persistableActivityQuery(searchParams.aq)
    if ((searchParams.mq ?? '') === mq && (searchParams.aq ?? '') === aq) {
        return null
    }
    return { ...searchParams, mq: mq || undefined, aq: aq || undefined }
}

const RANGE_DURATION: Record<HubRange, [number, 'hour' | 'day']> = {
    '24h': [24, 'hour'],
    '7d': [7, 'day'],
    '30d': [30, 'day'],
    '90d': [90, 'day'],
}

/** The start of a range as a datetime, for endpoints that take no preset. The send log keeps 30 days, so a longer range reads what it has. */
export function rangeStart(range: HubRange, now: dayjs.Dayjs = dayjs()): string {
    const [amount, unit] = RANGE_DURATION[range]
    return now.subtract(amount, unit).toISOString()
}

export const RANGE_LABELS: Record<HubRange, string> = {
    '24h': 'Last 24 hours',
    '7d': 'Last 7 days',
    '30d': 'Last 30 days',
    '90d': 'Last 90 days',
}
