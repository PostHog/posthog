import type { CaptureResult } from 'posthog-js'

import { limitTaxonomyLoadProperties } from './taxonomyLoadUrlRedaction'

const SENT = {
    kind: 'event',
    token: 'phc_test',
    $session_id: 'session',
    $current_url: 'https://app.example.com/project/1/dashboard/2?query_filters=a%40example.com',
    $pathname: '/project/1/person/a%40example.com',
    $host: 'app.example.com',
    $session_entry_url: 'https://app.example.com/project/1/person/a%40example.com',
    $session_entry_pathname: '/project/1/person/a%40example.com',
    $referrer: 'https://app.example.com/project/1/persons?search=a%40example.com',
    $session_entry_gclid: 'click-id',
    current_total_amount_usd: 120,
}

describe('limitTaxonomyLoadProperties', () => {
    it.each([
        ['taxonomy list loaded', { kind: 'event', token: 'phc_test', $session_id: 'session' }],
        ['$pageview', SENT],
    ])('sends %s with %o', (event, expected) => {
        const result = limitTaxonomyLoadProperties({ event, properties: SENT } as unknown as CaptureResult)
        expect(result?.properties).toEqual(expected)
    })
})
