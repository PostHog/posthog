import type { CaptureResult } from 'posthog-js'

import { stripTaxonomyLoadUrls } from './taxonomyLoadTiming'

const URL_WITH_FILTERS = 'https://app.example.com/project/1/dashboard/2?query_filters=a%40example.com#tile'

describe('stripTaxonomyLoadUrls', () => {
    it.each([
        ['taxonomy list loaded', 'https://app.example.com/project/1/dashboard/2'],
        ['$pageview', URL_WITH_FILTERS],
    ])('sends %s with every URL as %s', (event, expected) => {
        const result = stripTaxonomyLoadUrls({
            event,
            properties: {
                $current_url: URL_WITH_FILTERS,
                $session_entry_url: URL_WITH_FILTERS,
                $referrer: URL_WITH_FILTERS,
            },
        } as unknown as CaptureResult)
        expect(result?.properties).toMatchObject({
            $current_url: expected,
            $session_entry_url: expected,
            $referrer: expected,
        })
    })
})
