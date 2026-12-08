import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { z } from 'zod'

import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import { defineFilter } from '../filterDefinition'
import { FilterBar } from './FilterBar'

function kindPicking(value: string | undefined): ReturnType<typeof defineFilter> {
    return defineFilter<Record<string, never>, string>({
        type: 'test',
        addFilterOptions: [],
        pickerLabel: 'Test filter',
        configSchema: z.object({}).strict() as z.ZodType<Record<string, never>>,
        valueSchema: z.string(),
        Control: ({ defaultOpen }) => <div data-attr="test-control" data-open={String(!!defaultOpen)} />,
        Picker: ({ onPick }) => (
            <button data-attr="test-pick" onClick={() => onPick({ type: 'test', config: {} }, value)}>
                Pick
            </button>
        ),
    })
}

function Host({
    value,
    onBoard,
    onValueChange,
}: {
    value: string | undefined
    onBoard: SavedFilter[]
    onValueChange: jest.Mock
}): JSX.Element {
    const [filters, setFilters] = useState<SavedFilter[]>(onBoard)
    return (
        <FilterBar
            filters={filters}
            kinds={[kindPicking(value)]}
            values={{}}
            onValueChange={onValueChange}
            onAdd={(filter) => setFilters((current) => [...current, { ...filter, id: 'added' }])}
        />
    )
}

describe('FilterBar', () => {
    afterEach(cleanup)

    const suggested: SavedFilter = { id: 'suggested', type: 'test', config: {} }

    it.each([
        ['applies a value picked with the new filter', 'Chrome', [], [['added', 'Chrome']], 0],
        ['opens the new filter to pick a value when none was picked', undefined, [], [], 1],
        [
            'applies a value picked on a field the board already filters on',
            'Chrome',
            [suggested],
            [['suggested', 'Chrome']],
            0,
        ],
    ])('%s', async (_, value, onBoard, expectedChanges, openControls) => {
        const onValueChange = jest.fn()
        render(<Host value={value} onBoard={onBoard} onValueChange={onValueChange} />)

        fireEvent.click(screen.getByTestId('dashboard-v2-add-filter'))
        fireEvent.click(await screen.findByTestId('dashboard-v2-add-filter-picker'))
        fireEvent.click(await screen.findByTestId('test-pick'))

        expect(onValueChange.mock.calls).toEqual(expectedChanges)
        expect(document.querySelectorAll('[data-attr="test-control"][data-open="true"]')).toHaveLength(openControls)
    })
})
