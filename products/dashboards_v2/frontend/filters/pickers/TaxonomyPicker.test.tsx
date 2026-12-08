import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import type { TaxonomyItem, TaxonomyKind, TaxonomyValuesLoader } from './taxonomy'
import { TaxonomyPicker } from './TaxonomyPicker'
import { clearTaxonomyCache } from './useTaxonomy'

function kindOf(id: string, label: string, items: TaxonomyItem[]): TaxonomyKind {
    return {
        id,
        label,
        shortLabel: label,
        load: async (search) => ({
            items: items.filter((item) => item.label.toLowerCase().includes(search.toLowerCase())),
        }),
    }
}

const KINDS = [
    kindOf('event', 'Event properties', [
        { key: '$browser', label: 'Browser', type: 'String' },
        { key: '$os', label: 'OS', type: 'String' },
        { key: '$current_url', label: 'Current URL', type: 'String' },
    ]),
    kindOf('cohort', 'Cohorts', [{ key: '1', label: 'Paying customers' }]),
]

const loadValues: TaxonomyValuesLoader = async ({ item }) =>
    item.key === '$browser'
        ? [
              { value: 'Chrome', count: 60 },
              { value: 'Safari', count: 40 },
          ]
        : []

let namespace = 0

function renderPicker(): { onPick: jest.Mock; onPickValue: jest.Mock } {
    const onPick = jest.fn()
    const onPickValue = jest.fn()
    render(
        <TaxonomyPicker
            kinds={KINDS}
            variant="split"
            // Values are kept between opens, so each test gets its own.
            namespace={`test-${namespace++}`}
            loadValues={loadValues}
            onPick={onPick}
            onPickValue={onPickValue}
            renderPicked={(pick) => (pick.kind === 'cohort' ? null : <div>Condition for {pick.item.label}</div>)}
        />
    )
    return { onPick, onPickValue }
}

const row = async (label: string): Promise<HTMLElement> =>
    (await screen.findAllByTestId('dashboard-v2-taxonomy-option')).find((option) =>
        option.textContent?.includes(label)
    ) as HTMLElement
const detailsTitle = (): string | null => document.querySelector('.TaxonomyPicker__detailsTitle')?.textContent ?? null

describe('TaxonomyPicker', () => {
    beforeEach(() => clearTaxonomyCache())

    afterEach(cleanup)

    it('keeps the details on the clicked row while the pointer crosses others, and picks it on a second click', async () => {
        const { onPick } = renderPicker()

        fireEvent.click(await row('OS'))
        for (const label of ['Browser', 'Current URL']) {
            fireEvent.mouseEnter(await row(label))
        }
        expect(detailsTitle()).toBe('OS')

        fireEvent.click(await row('OS'))
        expect(await screen.findByText('Condition for OS')).toBeTruthy()

        fireEvent.click(await row('Paying customers'))
        fireEvent.click(await row('Paying customers'))
        expect(onPick.mock.calls).toEqual([[{ kind: 'cohort', item: { key: '1', label: 'Paying customers' } }]])
    })

    it('picks a value from the details pane, and a loaded value that matches the search', async () => {
        const { onPickValue } = renderPicker()

        const values = await screen.findAllByTestId('dashboard-v2-taxonomy-value')
        fireEvent.click(values.find((value) => value.textContent?.includes('Chrome')) as HTMLElement)
        fireEvent.change(screen.getByLabelText('Search'), { target: { value: 'saf' } })
        fireEvent.click(await screen.findByTestId('dashboard-v2-taxonomy-value-option'))

        const browser = { kind: 'event', item: { key: '$browser', label: 'Browser', type: 'String' } }
        expect(onPickValue.mock.calls).toEqual([
            [browser, 'Chrome'],
            [browser, 'Safari'],
        ])
    })
})
