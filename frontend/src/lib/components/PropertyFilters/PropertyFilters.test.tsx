import '@testing-library/jest-dom'

import { cleanup, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { Provider } from 'kea'

import { useMocks } from '~/mocks/jest'
import { actionsModel } from '~/models/actionsModel'
import { groupsModel } from '~/models/groupsModel'
import { propertyDefinitionsModel } from '~/models/propertyDefinitionsModel'
import { initKeaTests } from '~/test/init'
import { mockActionDefinition, mockGetEventDefinitions, mockGetPropertyDefinitions } from '~/test/mocks'
import { PropertyFilterType, PropertyOperator } from '~/types'

import { TaxonomicFilterGroupType } from '../TaxonomicFilter/types'
import { PropertyFilters, PropertyFiltersProps } from './PropertyFilters'

jest.mock('lib/components/AutoSizer', () => ({
    AutoSizer: ({ renderProp }: { renderProp: (size: { height: number; width: number }) => React.ReactNode }) =>
        renderProp({ height: 400, width: 400 }),
}))

describe('PropertyFilters', () => {
    beforeEach(() => {
        useMocks({
            get: {
                '/api/projects/:team/event_definitions': mockGetEventDefinitions,
                '/api/projects/:team/property_definitions': mockGetPropertyDefinitions,
                '/api/projects/:team/actions': { results: [mockActionDefinition] },
                '/api/environments/:team/persons/properties': [
                    { id: 1, name: 'location', count: 1 },
                    { id: 2, name: 'role', count: 2 },
                ],
                '/api/environments/:team/events/values': {
                    results: [{ name: 'Chrome' }, { name: 'Firefox' }, { name: 'Safari' }],
                    refreshing: false,
                },
            },
            post: {
                '/api/environments/:team/query': { results: [] },
            },
        })
        initKeaTests()
        actionsModel.mount()
        groupsModel.mount()
        propertyDefinitionsModel.mount()
    })

    afterEach(() => {
        cleanup()
    })

    function renderPropertyFilters(
        props: Partial<React.ComponentProps<typeof PropertyFilters>> = {}
    ): ReturnType<typeof render> & { onChange: jest.Mock } {
        const onChange = jest.fn()
        const result = render(
            <Provider>
                <PropertyFilters
                    pageKey="test-page"
                    onChange={onChange}
                    taxonomicGroupTypes={[
                        TaxonomicFilterGroupType.EventProperties,
                        TaxonomicFilterGroupType.PersonProperties,
                    ]}
                    {...props}
                />
            </Provider>
        )
        return { ...result, onChange }
    }

    const BROWSER_FILTER = {
        key: '$browser',
        type: PropertyFilterType.Event,
        value: 'Chrome',
        operator: PropertyOperator.Exact,
    } as const

    const OS_FILTER = {
        key: '$os',
        type: PropertyFilterType.Event,
        value: 'Mac',
        operator: PropertyOperator.Exact,
    } as const

    it('shows the logical divider tooltip on click', async () => {
        renderPropertyFilters({
            propertyFilters: [BROWSER_FILTER, OS_FILTER],
            logicalRowDivider: true,
            logicalRowDividerTooltip: 'Every filter in this condition set must match.',
        })

        await userEvent.click(screen.getByText('AND'))

        expect(await screen.findByText('Every filter in this condition set must match.')).toBeInTheDocument()
    })

    const splitControls: PropertyFiltersProps['renderControls'] = ({ addFilter, activeFilters }) => (
        <div>
            <div>{addFilter}</div>
            <div>{activeFilters}</div>
        </div>
    )

    it('focuses the value after choosing an event property with the keyboard', async () => {
        renderPropertyFilters({ taxonomicGroupTypes: [TaxonomicFilterGroupType.EventProperties] })
        await userEvent.click(screen.getByTestId('new-prop-filter-test-page'))
        await userEvent.type(await screen.findByTestId('taxonomic-filter-searchfield'), '$browser')
        await waitFor(() => expect(screen.getByTestId('prop-filter-event_properties-0')).toHaveTextContent('Browser'))
        await userEvent.keyboard('{Enter}')

        const value = within(await screen.findByTestId('taxonomic-value-select')).getByRole('textbox')
        expect(value).toHaveFocus()
        await userEvent.keyboard('Firefox')
        expect(value).toHaveValue('Firefox')
    })

    it.each([undefined, splitControls])('adds a filter with layout %p', async (renderControls) => {
        const { onChange } = renderPropertyFilters({ sendAllKeyUpdates: true, renderControls })

        await userEvent.click(screen.getByTestId('new-prop-filter-test-page'))

        await waitFor(() => {
            expect(screen.getByTestId('taxonomic-filter-searchfield')).toBeInTheDocument()
        })

        await userEvent.type(screen.getByTestId('taxonomic-filter-searchfield'), '$browser')

        await waitFor(() => {
            expect(screen.getAllByText('$browser').length).toBeGreaterThanOrEqual(1)
        })

        await waitFor(() => {
            expect(screen.getByTestId('prop-filter-event_properties-0').textContent).toMatch(/Browser/)
        })

        await userEvent.click(screen.getByTestId('prop-filter-event_properties-0'))

        await waitFor(() => {
            expect(onChange).toHaveBeenCalled()
        })
        const filters = onChange.mock.calls[onChange.mock.calls.length - 1][0]
        expect(filters[0].key).toBe('$browser')
        expect(filters[0].type).toBe('event')
    })

    it.each([undefined, splitControls])('removes the first filter with layout %p', async (renderControls) => {
        const { onChange } = renderPropertyFilters({
            propertyFilters: [BROWSER_FILTER, OS_FILTER],
            renderControls,
        })

        expect(screen.getByText(/Chrome/)).toBeInTheDocument()
        expect(screen.getByText(/Mac/)).toBeInTheDocument()

        const firstRow = screen.getByTestId('property-filter-0')
        const closeButton = firstRow.querySelector('.PropertyFilterButton--closeable .LemonButton')
        await userEvent.click(closeButton!)

        await waitFor(() => {
            expect(onChange).toHaveBeenCalled()
        })

        const remaining = onChange.mock.calls[onChange.mock.calls.length - 1][0]
        expect(remaining).toHaveLength(1)
        expect(remaining[0].key).toBe('$os')
        expect(remaining[0].value).toBe('Mac')
    })

    it('round-trip: onChange output fed back as props renders correctly', async () => {
        const onChange = jest.fn()
        const { rerender } = render(
            <Provider>
                <PropertyFilters
                    pageKey="round-trip"
                    onChange={onChange}
                    propertyFilters={[]}
                    taxonomicGroupTypes={[TaxonomicFilterGroupType.EventProperties]}
                    sendAllKeyUpdates={true}
                />
            </Provider>
        )

        await userEvent.click(screen.getByTestId('new-prop-filter-round-trip'))
        await waitFor(() => {
            expect(screen.getByTestId('taxonomic-filter-searchfield')).toBeInTheDocument()
        })

        await userEvent.type(screen.getByTestId('taxonomic-filter-searchfield'), '$browser')
        await waitFor(() => {
            expect(screen.getByTestId('prop-filter-event_properties-0').textContent).toMatch(/Browser/)
        })

        await userEvent.click(screen.getByTestId('prop-filter-event_properties-0'))
        await waitFor(() => {
            expect(onChange).toHaveBeenCalled()
        })

        // Feed onChange output back as props (simulates real parent component behavior)
        const outputFilters = onChange.mock.calls[onChange.mock.calls.length - 1][0]
        rerender(
            <Provider>
                <PropertyFilters
                    pageKey="round-trip"
                    onChange={onChange}
                    propertyFilters={outputFilters}
                    taxonomicGroupTypes={[TaxonomicFilterGroupType.EventProperties]}
                    sendAllKeyUpdates={true}
                />
            </Provider>
        )

        const pill = screen.getByTestId('property-filter-0').querySelector('.PropertyFilterButton-content')
        expect(pill?.textContent).toMatch(/Browser/)
    })

    it('does not crash when propertyFilters is a non-array (legacy / corrupted shape)', () => {
        // Regression test for "n.map is not a function" crash. The reducer's initial-state path
        // runs parseProperties, but the prop-change useEffect previously called setFilters directly
        // — so any consumer (e.g. a HogFlow with an event-shaped object stored in conversion.filters)
        // crashed the moment the picker re-rendered. PropertyFilters must tolerate the same input
        // shapes parseProperties does: arrays, PropertyGroup objects, and dict-style objects.
        const eventShapedObject = {
            events: [{ id: 'user_signed_up', name: 'user_signed_up', type: 'events', order: 0 }],
            source: 'events',
            actions: [],
        } as any

        expect(() =>
            renderPropertyFilters({
                propertyFilters: eventShapedObject,
            })
        ).not.toThrow()
    })

    it('does not change reducer state when re-rendered with same filter values', () => {
        const filters = [BROWSER_FILTER]
        const onChange = jest.fn()

        const { rerender } = render(
            <Provider>
                <PropertyFilters
                    pageKey="test-rerender"
                    onChange={onChange}
                    propertyFilters={[...filters]}
                    taxonomicGroupTypes={[TaxonomicFilterGroupType.EventProperties]}
                />
            </Provider>
        )

        expect(screen.getByTestId('property-filter-0')).toBeInTheDocument()

        const { propertyFilterLogic } = require('./propertyFilterLogic')
        const logic = propertyFilterLogic({ pageKey: 'test-rerender', onChange, sendAllKeyUpdates: false })
        const stateBefore = logic.values._filtersState

        rerender(
            <Provider>
                <PropertyFilters
                    pageKey="test-rerender"
                    onChange={onChange}
                    propertyFilters={[...filters]}
                    taxonomicGroupTypes={[TaxonomicFilterGroupType.EventProperties]}
                />
            </Provider>
        )

        expect(logic.values._filtersState).toBe(stateBefore)
        expect(screen.getByTestId('property-filter-0')).toBeInTheDocument()
    })

    it.each([undefined, splitControls])('keeps an in-progress filter with layout %p', async (renderControls) => {
        // Regression: a parent that re-renders frequently (e.g. a live-streaming
        // dashboard) passes a freshly `.filter()`-ed array each render. A property
        // picked but not yet given a value is never committed via onChange, so it is
        // absent from that array — it must not be wiped when the array reference churns.
        const onChange = jest.fn()
        const { rerender } = render(
            <Provider>
                <PropertyFilters
                    renderControls={renderControls}
                    pageKey="in-progress"
                    onChange={onChange}
                    propertyFilters={[]}
                    taxonomicGroupTypes={[TaxonomicFilterGroupType.EventProperties]}
                />
            </Provider>
        )

        await userEvent.click(screen.getByTestId('new-prop-filter-in-progress'))
        await waitFor(() => {
            expect(screen.getByTestId('taxonomic-filter-searchfield')).toBeInTheDocument()
        })
        await userEvent.type(screen.getByTestId('taxonomic-filter-searchfield'), '$browser')
        await waitFor(() => {
            expect(screen.getByTestId('prop-filter-event_properties-0').textContent).toMatch(/Browser/)
        })
        await userEvent.click(screen.getByTestId('prop-filter-event_properties-0'))

        // Property chosen, value not set yet → uncommitted, so the parent isn't notified.
        expect(onChange).not.toHaveBeenCalled()
        expect(screen.getByTestId('taxonomic-value-select')).toBeInTheDocument()

        // Parent re-renders with a new array reference holding the same (empty) content.
        rerender(
            <Provider>
                <PropertyFilters
                    renderControls={renderControls}
                    pageKey="in-progress"
                    onChange={onChange}
                    propertyFilters={[]}
                    taxonomicGroupTypes={[TaxonomicFilterGroupType.EventProperties]}
                />
            </Provider>
        )

        // The in-progress filter (and its value selector) survive.
        expect(screen.getByTestId('taxonomic-value-select')).toBeInTheDocument()
    })
})
