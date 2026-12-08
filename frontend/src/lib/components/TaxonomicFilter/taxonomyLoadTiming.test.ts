import type { CaptureResult } from 'posthog-js'

import { stripTaxonomyLoadUrls } from './taxonomyLoadTiming'

const URL_WITH_FILTERS = 'https://app.example.com/project/1/dashboard/2?query_filters=a%40example.com#tile'

describe('stripTaxonomyLoadUrls', () => {
    it.each([
        ['taxonomy list loaded', 'https://app.example.com/project/1/dashboard/2'],
        ['$pageview', URL_WITH_FILTERS],
    ])('sends %s with the URL %s', (event, expected) => {
        const result = stripTaxonomyLoadUrls({
            event,
            properties: { $current_url: URL_WITH_FILTERS },
        } as unknown as CaptureResult)
        expect(result?.properties.$current_url).toBe(expected)
    })
})
