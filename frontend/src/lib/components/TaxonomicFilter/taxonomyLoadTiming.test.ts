import type { CaptureResult } from 'posthog-js'

import { stripTaxonomyLoadUrls } from './taxonomyLoadTiming'

const URL_WITH_FILTERS = 'https://app.example.com/project/1/dashboard/2?query_filters=a%40example.com#tile'
const ENTRY_URL = 'https://app.example.com/project/1/persons?search=a%40example.com'

describe('stripTaxonomyLoadUrls', () => {
    it.each([
        [
            'taxonomy list loaded',
            { $current_url: 'https://app.example.com/project/1/dashboard/2', $pathname: '/project/1/dashboard/2' },
        ],
        [
            '$pageview',
            {
                $current_url: URL_WITH_FILTERS,
                $pathname: '/project/1/dashboard/2',
                $session_entry_url: ENTRY_URL,
                $referrer: ENTRY_URL,
            },
        ],
    ])('sends %s with %o', (event, expected) => {
        const result = stripTaxonomyLoadUrls({
            event,
            properties: {
                $current_url: URL_WITH_FILTERS,
                $pathname: '/project/1/dashboard/2',
                $session_entry_url: ENTRY_URL,
                $referrer: ENTRY_URL,
            },
        } as unknown as CaptureResult)
        expect(result?.properties).toEqual(expected)
    })
})
