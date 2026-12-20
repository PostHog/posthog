import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { toPaginatedResponse } from '~/mocks/handlers'
import { useMocks } from '~/mocks/jest'
import { cohortsModel } from '~/models/cohortsModel'
import { initKeaTests } from '~/test/init'
import { mockGetEventDefinitions, mockGetPropertyDefinitions } from '~/test/mocks'
import { FeatureFlagFilters, PropertyFilterType, PropertyOperator } from '~/types'

import { filteredPersonUpdateProperties } from 'products/feature_flags/frontend/FilteredPersonPropertyWarning'

import { FeatureFlagReleaseConditions } from './FeatureFlagReleaseConditions'
import { FeatureFlagReleaseConditionsCollapsible } from './FeatureFlagReleaseConditionsCollapsible'
import { QuillFeatureFlagReleaseConditionsCollapsible } from './QuillFeatureFlagReleaseConditionsCollapsible'

jest.mock('lib/components/AutoSizer', () => ({
    AutoSizer: ({ renderProp }: { renderProp: (size: { height: number; width: number }) => React.ReactNode }) =>
        renderProp({ height: 400, width: 400 }),
}))

const stalePropertyFilters: FeatureFlagFilters = {
    groups: [
        {
            properties: [
                {
                    type: PropertyFilterType.Person,
                    key: '$raw_user_agent',
                    value: 'MyApp/3.8.0',
                    operator: PropertyOperator.Exact,
                },
                {
                    type: PropertyFilterType.Person,
                    key: '$os_version',
                    value: '14',
                    operator: PropertyOperator.Exact,
                },
            ],
            rollout_percentage: 100,
            variant: null,
            sort_key: 'group-1',
        },
    ],
    multivariate: null,
    payloads: {},
}

const nonFilteredPersonFilters: FeatureFlagFilters = {
    groups: [
        {
            properties: [
                {
                    type: PropertyFilterType.Person,
                    key: 'email',
                    value: 'user@example.com',
                    operator: PropertyOperator.Exact,
                },
            ],
            rollout_percentage: 100,
            variant: null,
            sort_key: 'group-1',
        },
    ],
    multivariate: null,
    payloads: {},
}

describe('feature flag release conditions filtered person property warning', () => {
    beforeEach(async () => {
        initKeaTests()
        useMocks({
            get: {
                '/api/projects/:team/event_definitions': mockGetEventDefinitions,
                '/api/projects/:team/property_definitions': mockGetPropertyDefinitions,
                '/api/projects/:team/cohorts/': toPaginatedResponse([]),
                '/api/projects/:team/feature_flags/1234/': {
                    id: 1234,
                    key: 'test-flag',
                    filters: { groups: [], multivariate: null, payloads: {} },
                },
                '/api/projects/:team/actions': { results: [] },
            },
            post: {
                '/api/environments/:team/query': { results: [] },
                '/api/projects/:team/feature_flags/user_blast_radius': () => [200, { affected: 0, total: 2 }],
            },
        })
        cohortsModel.mount()
        await expectLogic(cohortsModel).toFinishAllListeners()
    })

    afterEach(() => {
        cleanup()
    })

    it.each([
        {
            editor: 'FeatureFlagReleaseConditions',
            component: <FeatureFlagReleaseConditions id="1234" filters={stalePropertyFilters} onChange={jest.fn()} />,
        },
        {
            editor: 'FeatureFlagReleaseConditionsCollapsible',
            component: (
                <FeatureFlagReleaseConditionsCollapsible
                    id="1234"
                    flagId={1234}
                    filters={stalePropertyFilters}
                    onChange={jest.fn()}
                />
            ),
        },
        {
            editor: 'QuillFeatureFlagReleaseConditionsCollapsible',
            component: (
                <QuillFeatureFlagReleaseConditionsCollapsible
                    id="1234"
                    filters={stalePropertyFilters}
                    onChange={jest.fn()}
                />
            ),
        },
    ])('$editor warns when targeting filtered auto-captured person properties', async ({ component }) => {
        render(<Provider>{component}</Provider>)

        const notice = await screen.findByTestId('filtered-person-property-warning')
        expect(notice).toHaveTextContent('$raw_user_agent')
        expect(notice).toHaveTextContent('$os_version')
        expect(notice).toHaveTextContent('setAllPersonProfilePropertiesAsPersonPropertiesForFlags')
    })

    it('stays silent when targeting ordinary persisted person properties', () => {
        render(
            <Provider>
                <FeatureFlagReleaseConditions id="1234" filters={nonFilteredPersonFilters} onChange={jest.fn()} />
            </Provider>
        )

        expect(screen.queryByTestId('filtered-person-property-warning')).not.toBeInTheDocument()
    })

    it('hides warning when FeatureFlagReleaseConditions is readOnly', () => {
        render(
            <Provider>
                <FeatureFlagReleaseConditions id="1234" filters={stalePropertyFilters} onChange={jest.fn()} readOnly />
            </Provider>
        )

        expect(screen.queryByTestId('filtered-person-property-warning')).not.toBeInTheDocument()
    })

    describe('filteredPersonUpdateProperties', () => {
        it('deduplicates keys and ignores non-person property filters', () => {
            expect(
                filteredPersonUpdateProperties([
                    {
                        type: PropertyFilterType.Person,
                        key: '$browser_version',
                        value: '129',
                        operator: PropertyOperator.Exact,
                    },
                    {
                        type: PropertyFilterType.Person,
                        key: '$browser_version',
                        value: '130',
                        operator: PropertyOperator.Exact,
                    },
                    {
                        type: PropertyFilterType.Event,
                        key: '$raw_user_agent',
                        value: 'foo',
                        operator: PropertyOperator.Exact,
                    },
                    { type: PropertyFilterType.Cohort, key: 'id', value: 1, operator: PropertyOperator.In },
                    {
                        type: PropertyFilterType.Person,
                        key: '$device_type',
                        value: 'Desktop',
                        operator: PropertyOperator.Exact,
                    },
                ])
            ).toEqual(['$browser_version', '$device_type'])
        })
    })
})
