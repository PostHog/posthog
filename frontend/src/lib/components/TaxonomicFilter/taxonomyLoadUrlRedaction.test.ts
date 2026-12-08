import type { CaptureResult } from 'posthog-js'

import { stripTaxonomyLoadUrls } from './taxonomyLoadUrlRedaction'

const PAGE = {
    $current_url: 'https://app.example.com/project/1/dashboard/2?query_filters=a%40example.com',
    $pathname: '/project/1/person/a%40example.com',
    $host: 'app.example.com',
    $session_entry_url: 'https://app.example.com/project/1/person/a%40example.com',
    $session_entry_pathname: '/project/1/person/a%40example.com',
    $referrer: 'https://app.example.com/project/1/persons?search=a%40example.com',
}

describe('stripTaxonomyLoadUrls', () => {
    it.each([
        ['taxonomy list loaded', { kind: 'event' }],
        ['$pageview', { kind: 'event', ...PAGE }],
    ])('sends %s with %o', (event, expected) => {
        const result = stripTaxonomyLoadUrls({
            event,
            properties: { kind: 'event', ...PAGE },
        } as unknown as CaptureResult)
        expect(result?.properties).toEqual(expected)
    })
})
