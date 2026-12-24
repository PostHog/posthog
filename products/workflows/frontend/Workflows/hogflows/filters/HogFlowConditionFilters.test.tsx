import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { recentTaxonomicFiltersLogic } from 'lib/components/TaxonomicFilter/recentTaxonomicFiltersLogic'
import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { MockResolverInfo } from '~/mocks/utils'
import { actionsModel } from '~/models/actionsModel'
import { groupsModel } from '~/models/groupsModel'
import { propertyDefinitionsModel } from '~/models/propertyDefinitionsModel'
import { initKeaTests } from '~/test/init'
import { mockActionDefinition, mockGetEventDefinitions, mockGetPropertyDefinitions } from '~/test/mocks'

import { TRIGGER_NODE_ID, workflowLogic } from '../../workflowLogic'
import { HogFlowConditionFilters } from './HogFlowConditionFilters'

jest.mock('lib/components/AutoSizer', () => ({
    AutoSizer: ({ renderProp }: { renderProp: (size: { height: number; width: number }) => React.ReactNode }) =>
        renderProp({ height: 400, width: 400 }),
}))

describe('HogFlowConditionFilters', () => {
    let propertyDefinitionUrls: URL[] = []
    let unmountWorkflowLogic: (() => void) | null = null

    beforeEach(async () => {
        propertyDefinitionUrls = []
        useMocks({
            get: {
                '/api/projects/:team/event_definitions': mockGetEventDefinitions,
                '/api/projects/:team/property_definitions': (info: MockResolverInfo) => {
                    propertyDefinitionUrls.push(new URL(info.request.url))
                    return mockGetPropertyDefinitions(info)
                },
                '/api/projects/:team/actions': { results: [mockActionDefinition] },
                '/api/environments/:team/persons/properties': [],
                '/api/environments/:team/events/values': { results: [], refreshing: false },
                '/api/environments/:team_id/quick_filters/': { results: [] },
            },
            post: {
                '/api/environments/:team/query': { results: [] },
            },
        })
        initKeaTests()
        actionsModel.mount()
        groupsModel.mount()
        propertyDefinitionsModel.mount()
        recentTaxonomicFiltersLogic.mount()
        const logic = workflowLogic({ id: 'new' })
        unmountWorkflowLogic = logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setWorkflowActionConfig(TRIGGER_NODE_ID, {
            type: 'event',
            filters: { events: [{ id: 'order placed', name: 'Order placed', type: 'events' }] },
        })
    })

    afterEach(() => {
        unmountWorkflowLogic?.()
        unmountWorkflowLogic = null
        cleanup()
    })

    it.each([
        {
            editor: 'flat editor',
            filterGroups: false,
            openTestId: 'new-prop-filter-HogFlowPropertyFilters.trigger-scope',
        },
        { editor: 'filter group editor', filterGroups: true, openTestId: 'property-select-toggle-0' },
    ])(
        'lists the properties of the trigger event when adding a filter in the $editor',
        async ({ filterGroups, openTestId }) => {
            if (filterGroups) {
                featureFlagLogic.actions.setFeatureFlags([FEATURE_FLAGS.WORKFLOWS_CONDITION_FILTER_GROUPS], {
                    [FEATURE_FLAGS.WORKFLOWS_CONDITION_FILTER_GROUPS]: true,
                })
            }
            render(
                <Provider>
                    <HogFlowConditionFilters filtersKey="trigger-scope" filters={{}} setFilters={jest.fn()} />
                </Provider>
            )

            fireEvent.click(await screen.findByTestId(openTestId))
            fireEvent.click(await screen.findByTestId('taxonomic-category-dropdown-trigger-pill'))
            fireEvent.click(await screen.findByTestId('taxonomic-category-dropdown-item-event_properties'))

            await waitFor(() => {
                expect(
                    propertyDefinitionUrls.some(
                        (url) =>
                            url.searchParams.get('filter_by_event_names') === 'true' &&
                            url.searchParams.get('event_names') === JSON.stringify(['order placed'])
                    )
                ).toBe(true)
            })
        }
    )
})
