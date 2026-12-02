import type { SignalScoutMessageRouteApi } from 'products/signals/frontend/generated/api.schemas'
import { SignalScoutMessageDeliveryTargetTypeEnumApi } from 'products/signals/frontend/generated/api.schemas'

// Mirror MAX_MESSAGE_ROUTES, MAX_ROUTE_TARGETS, MAX_ROUTE_KEY_LENGTH, MAX_ROUTE_WHEN_LENGTH and ROUTE_KEY_RE in
// `scout_harness/message_routes.py`, so a route the form accepts is one the config API accepts.
export const MAX_SCOUT_MESSAGE_ROUTES = 10
export const MAX_SCOUT_MESSAGE_ROUTE_TARGETS = 5
export const MAX_SCOUT_MESSAGE_ROUTE_KEY_LENGTH = 64
export const MAX_SCOUT_MESSAGE_ROUTE_WHEN_LENGTH = 300
const ROUTE_KEY_RE = /^[a-z0-9]+(?:-[a-z0-9]+)*$/

export interface ScoutMessageRouteDraft {
    key: string
    when: string
    /** Channels in the picker's `channel_id|#name` format. */
    channels: string[]
    /** Members in the picker's `member_id|@name` format. */
    users: string[]
}

export const EMPTY_SCOUT_MESSAGE_ROUTE: ScoutMessageRouteDraft = { key: '', when: '', channels: [], users: [] }

export function scoutMessageRouteToDraft(route: SignalScoutMessageRouteApi): ScoutMessageRouteDraft {
    const channels: string[] = []
    const users: string[] = []
    for (const target of route.to) {
        if (target.type === SignalScoutMessageDeliveryTargetTypeEnumApi.SlackChannel && target.channel) {
            channels.push(target.channel)
        } else if (target.type === SignalScoutMessageDeliveryTargetTypeEnumApi.SlackDm && target.user) {
            users.push(target.user)
        }
    }
    return { key: route.key, when: route.when, channels, users }
}

export function scoutMessageDraftToRoute(draft: ScoutMessageRouteDraft): SignalScoutMessageRouteApi {
    return {
        key: draft.key.trim(),
        when: draft.when.trim(),
        to: [
            ...draft.channels.map((channel) => ({
                type: SignalScoutMessageDeliveryTargetTypeEnumApi.SlackChannel,
                channel,
            })),
            ...draft.users.map((user) => ({ type: SignalScoutMessageDeliveryTargetTypeEnumApi.SlackDm, user })),
        ],
    }
}

/** Lowercases a typed route name and turns spaces and underscores into hyphens, leaving the rest to validation. */
export function normalizeScoutMessageRouteKey(value: string): string {
    return value.toLowerCase().replace(/[\s_]+/g, '-')
}

/** Why the config API would refuse this route, or null when it would accept it. */
export function scoutMessageRouteError(draft: ScoutMessageRouteDraft, otherKeys: string[]): string | null {
    const key = draft.key.trim()
    const when = draft.when.trim()
    const targetCount = draft.channels.length + draft.users.length
    if (!key) {
        return 'Give the route a name'
    }
    if (key.length > MAX_SCOUT_MESSAGE_ROUTE_KEY_LENGTH) {
        return `Keep the name to ${MAX_SCOUT_MESSAGE_ROUTE_KEY_LENGTH} characters`
    }
    if (!ROUTE_KEY_RE.test(key)) {
        return 'Use lowercase letters, numbers, and single hyphens in the name, like outside-team-change'
    }
    if (otherKeys.includes(key)) {
        return 'Another route already has this name'
    }
    if (!when) {
        return 'Describe when the scout should send a message'
    }
    if (when.length > MAX_SCOUT_MESSAGE_ROUTE_WHEN_LENGTH) {
        return `Keep the condition to ${MAX_SCOUT_MESSAGE_ROUTE_WHEN_LENGTH} characters`
    }
    if (targetCount === 0) {
        return 'Pick a channel or at least one person'
    }
    if (targetCount > MAX_SCOUT_MESSAGE_ROUTE_TARGETS) {
        return `Pick at most ${MAX_SCOUT_MESSAGE_ROUTE_TARGETS} channels and people in total`
    }
    return null
}

/** Why the daily message limit cannot be saved, or null when it can. Null means the project default. */
export function scoutMessageCapError(limit: number | null, ceiling: number): string | null {
    if (limit === null) {
        return null
    }
    if (!Number.isInteger(limit) || limit < 0 || limit > ceiling) {
        return `Enter a daily limit from 0 to ${ceiling}, or use the project default`
    }
    return null
}
