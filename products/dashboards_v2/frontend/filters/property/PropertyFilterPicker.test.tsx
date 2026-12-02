import { fireEvent, render, screen, within } from '@testing-library/react'

import { PropertyFilterPicker } from './PropertyFilterPicker'

describe('PropertyFilterPicker', () => {
    it('lists each source under its own section and picks the config of the row chosen', async () => {
        const onPick = jest.fn()
        render(
            <PropertyFilterPicker
                filters={[]}
                onPick={onPick}
                onClose={jest.fn()}
                search={{
                    label: 'More properties',
                    load: async () => [
                        { key: 'plan', label: 'Plan', source: 'event' },
                        { key: 'plan', label: 'Plan', source: 'person' },
                        {
                            key: 'plan',
                            label: 'Plan',
                            source: 'group',
                            groupTypeIndex: 1,
                            section: 'Account properties',
                        },
                        { key: '42', label: 'Paying customers', source: 'cohort' },
                    ],
                }}
            />
        )

        fireEvent.change(screen.getByPlaceholderText('Search properties and cohorts'), { target: { value: 'P' } })
        const events = await screen.findByRole('group', { name: 'Event properties' })
        expect(within(events).getByText('Plan')).toBeTruthy()
        fireEvent.click(within(screen.getByRole('group', { name: 'Person properties' })).getByText('Plan'))
        fireEvent.click(within(screen.getByRole('group', { name: 'Account properties' })).getByText('Plan'))
        fireEvent.click(within(screen.getByRole('group', { name: 'Cohorts' })).getByText('Paying customers'))

        expect(onPick.mock.calls.map(([filter]) => filter)).toEqual([
            { type: 'property', label: 'Plan', config: { key: 'plan', source: 'person' } },
            { type: 'property', label: 'Plan', config: { key: 'plan', source: 'group', groupTypeIndex: 1 } },
            { type: 'property', label: 'Paying customers', config: { key: '42', source: 'cohort' } },
        ])
    })
})
