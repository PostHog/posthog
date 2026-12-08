import type { CaptureResult } from 'posthog-js'

import { limitTaxonomyLoadProperties } from './taxonomyLoadUrlRedaction'

const SENT = {
    kind: 'event',
    token: 'phc_test',
    distinct_id: 'user-1',
    $session_id: 'session',
    $device_id: 'device',
    $groups: { project: 'p1', organization: 'o1', instance: 'https://posthog.internal.example' },
    $current_url: 'https://app.example.com/project/1/dashboard/2?query_filters=a%40example.com',
    $pathname: '/project/1/person/a%40example.com',
    $host: 'app.example.com',
    $session_entry_url: 'https://app.example.com/project/1/person/a%40example.com',
    $session_entry_pathname: '/project/1/person/a%40example.com',
    $referrer: 'https://app.example.com/project/1/persons?search=a%40example.com',
    $session_entry_gclid: 'click-id',
    $active_feature_flags: ['billing-access'],
    '$feature/billing-access': true,
    current_total_amount_usd: 120,
}

const SET = { $initial_utm_source: 'newsletter' }

describe('limitTaxonomyLoadProperties', () => {
    it.each([
        [
            'taxonomy list loaded',
            {
                kind: 'event',
                token: 'phc_test',
                $groups: { project: 'p1', organization: 'o1' },
                distinct_id: 'event-uuid',
                $process_person_profile: false,
                $ip: '127.0.0.1',
                $geoip_disable: true,
            },
            undefined,
        ],
        ['$pageview', SENT, SET],
    ])('sends %s with %o', (event, expected, expectedSet) => {
        const result = limitTaxonomyLoadProperties({
            event,
            uuid: 'event-uuid',
            properties: SENT,
            $set: SET,
        } as unknown as CaptureResult)
        expect(result?.properties).toEqual(expected)
        expect(result?.$set).toEqual(expectedSet)
    })
})
