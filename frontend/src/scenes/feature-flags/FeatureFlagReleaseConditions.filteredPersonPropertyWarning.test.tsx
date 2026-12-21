import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'
import fs from 'node:fs'
import path from 'node:path'

import { toPaginatedResponse } from '~/mocks/handlers'
import { useMocks } from '~/mocks/jest'
import { cohortsModel } from '~/models/cohortsModel'
import { initKeaTests } from '~/test/init'
import { mockGetEventDefinitions, mockGetPropertyDefinitions } from '~/test/mocks'
import { AnyPropertyFilter, FeatureFlagFilters, PropertyFilterType, PropertyOperator } from '~/types'

import {
    FILTERED_PERSON_UPDATE_PROPERTIES,
    filteredPersonUpdateProperties,
} from 'products/feature_flags/frontend/FilteredPersonPropertyWarning'

import { NEW_FLAG, featureFlagLogic } from './featureFlagLogic'
import { FeatureFlagReleaseConditions } from './FeatureFlagReleaseConditions'
import { FeatureFlagReleaseConditionsCollapsible } from './FeatureFlagReleaseConditionsCollapsible'
import { FeatureFlagRulesV2Editor } from './FeatureFlagRulesV2Editor'
import { QuillFeatureFlagReleaseConditionsCollapsible } from './QuillFeatureFlagReleaseConditionsCollapsible'

jest.mock('lib/components/AutoSizer', () => ({
    AutoSizer: ({ renderProp }: { renderProp: (size: { height: number; width: number }) => React.ReactNode }) =>
        renderProp({ height: 400, width: 400 }),
}))

jest.mock('./JSONEditorInput', () => ({
    JSONEditorInput: ({ value, onChange }: { value: string; onChange: (value: string) => void }): JSX.Element => (
        <textarea value={value} onChange={(event) => onChange(event.target.value)} />
    ),
}))

const V2_STALE_FLAG = {
    ...NEW_FLAG,
    id: 7,
    key: 'stale-v2-flag',
    name: 'Stale v2 flag',
    version: 3,
    filters: {
        version: 2,
        return_type: 'boolean',
        default_value: false,
        rules: [
            {
                id: 'rule-stale',
                rule_type: 'targeted_release',
                description: 'Users on filtered properties',
                targeting: {
                    properties: [
                        {
                            type: PropertyFilterType.Person,
                            key: '$raw_user_agent',
                            value: 'MyApp/3.8.0',
                            operator: PropertyOperator.Exact,
                        },
                        // Rules V2 / imported filters may omit `type` for person properties
                        {
                            key: '$os_version',
                            value: '14',
                            operator: PropertyOperator.Exact,
                        },
                    ],
                },
                value: true,
            },
        ],
    },
}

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
                '/api/projects/:team/feature_flags/7/': V2_STALE_FLAG,
                '/api/projects/:team/feature_flags/:id/status': { status: 'active', reason: 'mock reason' },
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

    it('RulesV2RuleEditor warns when rule targeting uses filtered or typeless person properties', async () => {
        const pageLogic = featureFlagLogic({ id: 7 })
        pageLogic.mount()
        await expectLogic(pageLogic).toDispatchActions(['loadFeatureFlagSuccess']).toFinishAllListeners()

        render(
            <Provider>
                <FeatureFlagRulesV2Editor id={7} />
            </Provider>
        )

        const notice = await screen.findByTestId('filtered-person-property-warning')
        expect(notice).toHaveTextContent('$raw_user_agent')
        expect(notice).toHaveTextContent('$os_version')
        expect(notice).toHaveTextContent('setAllPersonProfilePropertiesAsPersonPropertiesForFlags')
    })

    describe('filteredPersonUpdateProperties', () => {
        it('deduplicates keys, accepts typeless person filters, and ignores non-person property filters', () => {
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
                        key: '$raw_user_agent',
                        value: 'MyApp/3.8.0',
                        operator: PropertyOperator.Exact,
                    } as AnyPropertyFilter,
                    {
                        type: PropertyFilterType.Event,
                        key: '$os_version',
                        value: '14',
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
            ).toEqual(['$browser_version', '$raw_user_agent', '$device_type'])
        })

        it('matches FILTERED_PERSON_UPDATE_PROPERTIES in rust/personhog-leader/src/person_update.rs', () => {
            const rustSource = fs.readFileSync(
                path.resolve(__dirname, '../../../../rust/personhog-leader/src/person_update.rs'),
                'utf8'
            )
            const match = rustSource.match(
                /static\s+FILTERED_PERSON_UPDATE_PROPERTIES[\s\S]*?HashSet::from\(\[([\s\S]*?)\]\)/
            )
            expect(match).not.toBeNull()
            const rustKeys = [...match![1].matchAll(/"([^"]+)"/g)].map((m) => m[1])
            expect(rustKeys.length).toBeGreaterThan(0)
            expect([...FILTERED_PERSON_UPDATE_PROPERTIES].sort()).toEqual([...new Set(rustKeys)].sort())
        })
    })
})
