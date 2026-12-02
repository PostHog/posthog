import type { SignalScoutMessageRouteApi } from 'products/signals/frontend/generated/api.schemas'

import {
    normalizeScoutMessageRouteKey,
    scoutMessageCapError,
    scoutMessageDraftToRoute,
    type ScoutMessageRouteDraft,
    scoutMessageRouteError,
    scoutMessageRouteToDraft,
} from './scoutMessageRoutes'

const VALID: ScoutMessageRouteDraft = {
    key: 'big-change',
    when: 'A pull request from outside the team changes billing',
    channels: ['C0456DEF789|#alerts'],
    users: [],
}

describe('scoutMessageRoutes', () => {
    it('keeps every stored target when a route goes through the form unchanged', () => {
        const stored: SignalScoutMessageRouteApi = {
            key: 'big-change',
            when: 'When it happens',
            to: [
                { type: 'slack_dm', user: 'U0123ABC456|@ana' },
                { type: 'slack_channel', channel: 'C0456DEF789|#alerts' },
                { type: 'slack_channel', channel: 'C0999XYZ000' },
            ],
        }

        const roundTripped = scoutMessageDraftToRoute(scoutMessageRouteToDraft(stored))

        expect(roundTripped.key).toEqual(stored.key)
        expect(roundTripped.when).toEqual(stored.when)
        expect([...roundTripped.to].sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)))).toEqual(
            [...stored.to].sort((a, b) => JSON.stringify(a).localeCompare(JSON.stringify(b)))
        )
    })

    it.each<[string, Partial<ScoutMessageRouteDraft>, string[], string | null]>([
        ['a complete route', {}, [], null],
        ['a blank name', { key: '  ' }, [], 'Give the route a name'],
        [
            'a name the API pattern refuses',
            { key: 'big--change' },
            [],
            'Use lowercase letters, numbers, and single hyphens in the name, like outside-team-change',
        ],
        ['a name over the limit', { key: 'a'.repeat(65) }, [], 'Keep the name to 64 characters'],
        ['a duplicate name', {}, ['big-change'], 'Another route already has this name'],
        ['a blank condition', { when: ' ' }, [], 'Describe when the scout should send a message'],
        ['a condition over the limit', { when: 'a'.repeat(301) }, [], 'Keep the condition to 300 characters'],
        ['no recipients', { channels: [], users: [] }, [], 'Pick a channel or at least one person'],
        [
            'more recipients than a route holds',
            { channels: ['C1', 'C2', 'C3'], users: ['U1', 'U2', 'U3'] },
            [],
            'Pick at most 5 channels and people in total',
        ],
    ])('validates %s', (_name, changes, otherKeys, expected) => {
        expect(scoutMessageRouteError({ ...VALID, ...changes }, otherKeys)).toEqual(expected)
    })

    it('normalizes a typed name toward the slug the API accepts', () => {
        expect(normalizeScoutMessageRouteKey('Big Change_now')).toEqual('big-change-now')
    })

    it.each<[number | null, string | null]>([
        [null, null],
        [0, null],
        [24, null],
        [25, 'Enter a daily limit from 0 to 24, or use the project default'],
        [-1, 'Enter a daily limit from 0 to 24, or use the project default'],
        [1.5, 'Enter a daily limit from 0 to 24, or use the project default'],
    ])('checks a daily limit of %s against the ceiling', (limit, expected) => {
        expect(scoutMessageCapError(limit, 24)).toEqual(expected)
    })
})
