import type {
    BillingAlertConfigurationApi,
    BillingAlertEventApi,
} from 'products/billing/frontend/generated/api.schemas'

import { eventTag, historyPoint } from './BillingAlertHistory'

const alert = { threshold_value: '100.000000' } as BillingAlertConfigurationApi

function event(overrides: Partial<BillingAlertEventApi>): BillingAlertEventApi {
    return {
        occurred_at: '2026-07-21T08:00:00Z',
        kind: 'check',
        previous_state: 'not_firing',
        state: 'not_firing',
        value: 150,
        error_message: null,
        ...overrides,
    }
}

describe('billing alert history', () => {
    it.each([
        ['a failed check', event({ value: null, error_message: 'Billing alert data fetch failed.' })],
        ['a change a person made', event({ kind: 'snooze', value: null })],
    ])('does not chart %s', (_, entry) => {
        expect(historyPoint(alert, entry)).toBeNull()
    })

    it.each([
        ['the check that starts a firing', event({ state: 'firing' }), true],
        ['a check while already firing', event({ previous_state: 'firing', state: 'firing' }), false],
    ])('marks %s as a firing edge only when it starts one', (_, entry, fired) => {
        expect(historyPoint(alert, entry)?.firedAtTime).toBe(fired)
    })

    it.each([
        [150, true],
        [50, false],
    ])('classifies a value of %s against the current threshold', (value, wouldFire) => {
        expect(historyPoint(alert, event({ value }))?.wouldFireUnderCurrentConfiguration).toBe(wouldFire)
    })

    it.each([
        [event({ previous_state: 'firing', state: 'not_firing' }), 'Resolved'],
        [event({ value: null, error_message: 'Billing alert data fetch failed.' }), 'Check failed'],
        [event({ kind: 'config_change', value: null }), 'Edited'],
    ])('labels each entry by what it did', (entry, label) => {
        expect(eventTag(entry).label).toBe(label)
    })
})
