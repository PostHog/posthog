import posthog from 'posthog-js'

import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { expectLogic } from '~/test/keaTestUtils'

import type { MetricSuggestionListApi } from './generated/api.schemas'
import { metricSuggestionsLogic } from './metricSuggestionsLogic'

const SUGGESTIONS: MetricSuggestionListApi = {
    enabled: true,
    query_access: true,
    results: [
        {
            name: 'purchaseRevenue',
            variants: [
                {
                    id: 'revenue',
                    proposal: {
                        name: 'purchaseRevenue',
                        description: '',
                        definition: 'SELECT sum(amount) FROM events',
                        measures: 1,
                        people: 2,
                        views: 2,
                        built: 2,
                        charts: [],
                        other_charts: 0,
                        surfaces: [],
                        agents: null,
                        complexity: 1,
                        priority: 1,
                    },
                },
            ],
        },
    ],
}

const LIST_URL = '/api/projects/:team_id/data_catalog/metric_suggestions/'
const REFRESHED_EVENT = 'data catalog suggested metrics refreshed'

describe('metricSuggestionsLogic', () => {
    let capture: jest.SpyInstance

    beforeEach(() => {
        useMocks({ get: { [LIST_URL]: SUGGESTIONS } })
        initKeaTests()
        capture = jest.spyOn(posthog, 'capture').mockImplementation()
    })

    it.each([
        [
            'a run starts',
            [202],
            'success',
            'Suggested metrics are refreshing. Reload the page later to see the new list.',
            'started',
        ],
        [
            'the project is not eligible',
            [403, { detail: 'Suggested metrics need AI data processing approved for your organization.' }],
            'error',
            'Suggested metrics need AI data processing approved for your organization.',
            'not_allowed',
        ],
        [
            'a run is already in flight',
            [409, { detail: 'Suggested metrics are already refreshing for this project.' }],
            'info',
            'Suggested metrics are already refreshing for this project.',
            'already_running',
        ],
        [
            'a run started less than an hour ago',
            [429, {}],
            'error',
            'A refresh of suggested metrics started less than an hour ago for this project. Try again later.',
            'too_soon',
        ],
        [
            'the rollout list is unreadable',
            [503, {}],
            'error',
            "Suggested metrics can't refresh right now. Try again in a few minutes.",
            'unavailable',
        ],
        [
            'the server fails',
            [500],
            'error',
            "Couldn't refresh suggested metrics. Try again in a few minutes.",
            'failed',
        ],
    ] as const)('tells the person when %s', async (_, response, toastKind, message, outcome) => {
        useMocks({ post: { [`${LIST_URL}refresh/`]: [...response] } })
        const toast = jest.spyOn(lemonToast, toastKind).mockImplementation()
        metricSuggestionsLogic.mount()

        metricSuggestionsLogic.actions.refreshSuggestions()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()

        expect(toast).toHaveBeenCalledWith(message)
        expect(capture).toHaveBeenCalledWith(REFRESHED_EVENT, { outcome })
    })

    it('retries a failed first load of the list one time', async () => {
        let calls = 0
        useMocks({ get: { [LIST_URL]: () => (++calls === 1 ? [500, {}] : [200, SUGGESTIONS]) } })
        metricSuggestionsLogic.mount()
        await expectLogic(metricSuggestionsLogic).toFinishAllListeners()

        expect(metricSuggestionsLogic.values.entries).toEqual(SUGGESTIONS.results)
        expect(metricSuggestionsLogic.values.suggestionsLoadFailed).toBe(false)
    })
})
