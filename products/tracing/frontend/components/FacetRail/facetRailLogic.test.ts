import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'
import { PropertyFilterType, PropertyOperator, UniversalFiltersGroup } from '~/types'

import { tracingFiltersLogic } from '../../tracingFiltersLogic'
import { facetRailLogic } from './facetRailLogic'
import { FacetSelection, FacetSource, FilterGroupFacetSource, facetFilterSelection, facetSelection } from './facets'

const SERVICE_SOURCE: FacetSource = { type: 'column', column: 'service_name' }
const STATUS_SOURCE: FilterGroupFacetSource = { type: 'column', column: 'status_code' }
const NAMESPACE_SOURCE: FilterGroupFacetSource = { type: 'resourceAttribute', key: 'k8s.namespace.name' }

describe('facetRailLogic', () => {
    let filtersLogic: ReturnType<typeof tracingFiltersLogic.build>
    let logic: ReturnType<typeof facetRailLogic.build>

    beforeEach(() => {
        initKeaTests()
        filtersLogic = tracingFiltersLogic({ id: 'test' })
        filtersLogic.mount()
        logic = facetRailLogic({ id: 'test' })
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        filtersLogic.unmount()
    })

    describe('service cycling', () => {
        const read = (): FacetSelection =>
            facetSelection(filtersLogic.values.filterGroup, filtersLogic.values.serviceNames, SERVICE_SOURCE)
        const click = async (value: string): Promise<void> => {
            await expectLogic(logic, () => logic.actions.toggleFacetValue(SERVICE_SOURCE, value)).toFinishAllListeners()
        }

        it('includes through serviceNames, excludes through an is_not span filter, then clears', async () => {
            await click('api')
            expect(filtersLogic.values.serviceNames).toEqual(['api'])
            expect(read()).toEqual({ included: ['api'], excluded: [] })

            await click('api')
            expect(filtersLogic.values.serviceNames).toEqual([])
            expect((filtersLogic.values.filterGroup.values[0] as UniversalFiltersGroup).values).toEqual([
                {
                    key: 'service_name',
                    type: PropertyFilterType.Span,
                    operator: PropertyOperator.IsNot,
                    value: ['api'],
                },
            ])
            expect(read()).toEqual({ included: [], excluded: ['api'] })

            await click('api')
            expect(read()).toEqual({ included: [], excluded: [] })
            expect((filtersLogic.values.filterGroup.values[0] as UniversalFiltersGroup).values).toEqual([])
        })

        it('cycles relative to services already selected outside the rail', async () => {
            filtersLogic.actions.setServiceNames(['worker'])

            await click('api')
            expect(read()).toEqual({ included: ['worker', 'api'], excluded: [] })

            await click('worker')
            expect(read()).toEqual({ included: ['api'], excluded: ['worker'] })
        })
    })

    describe.each<[string, FilterGroupFacetSource]>([
        ['status column facet', STATUS_SOURCE],
        ['resource-attribute facet', NAMESPACE_SOURCE],
    ])('%s cycling', (_, source) => {
        const read = (): FacetSelection => facetFilterSelection(filtersLogic.values.filterGroup, source)
        const click = async (value: string): Promise<void> => {
            await expectLogic(logic, () => logic.actions.toggleFacetValue(source, value)).toFinishAllListeners()
        }

        it('cycles a value included → excluded → cleared through the shared filters logic', async () => {
            await click('a')
            expect(read()).toEqual({ included: ['a'], excluded: [] })

            await click('a')
            expect(read()).toEqual({ included: [], excluded: ['a'] })

            await click('a')
            expect(read()).toEqual({ included: [], excluded: [] })
            expect((filtersLogic.values.filterGroup.values[0] as UniversalFiltersGroup).values).toEqual([])
        })

        it('holds one value included while another is excluded', async () => {
            await click('a')
            await click('b')
            expect(read()).toEqual({ included: ['a', 'b'], excluded: [] })

            await click('a')
            expect(read()).toEqual({ included: ['b'], excluded: ['a'] })
        })
    })

    describe('facet collapse', () => {
        it('adds a facet to the collapsed set, then removes it on the second toggle', () => {
            logic.actions.toggleFacetCollapsed('service')
            expect(logic.values.collapsedFacets).toContain('service')

            logic.actions.toggleFacetCollapsed('status')
            expect(logic.values.collapsedFacets).toEqual(expect.arrayContaining(['service', 'status']))

            logic.actions.toggleFacetCollapsed('service')
            expect(logic.values.collapsedFacets).not.toContain('service')
            expect(logic.values.collapsedFacets).toContain('status')
        })
    })
})
