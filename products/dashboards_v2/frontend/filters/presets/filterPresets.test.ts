import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import { selectFilterSpec } from '../select/selectFilterSpec'
import { type FilterPreset, appliedPreset, presetFilters, presetValues } from './filterPresets'

const kinds = [selectFilterSpec([])]
const select = (key: string): Omit<SavedFilter, 'id'> => ({ type: 'select', config: { key, options: [] } })

const board: SavedFilter[] = [
    { id: 'device', ...select('$device_type') },
    { id: 'browser', ...select('$browser') },
]
const mobile: FilterPreset = {
    key: 'mobile',
    label: 'Mobile on example.com',
    filters: [
        { filter: select('$device_type'), value: ['Mobile'] },
        { filter: select('$host'), value: ['example.com'] },
    ],
}

describe('filter presets', () => {
    it('reuses the board filter on a field, adds one for a missing field, and clears the rest', () => {
        const added = presetFilters([mobile], board, kinds)
        expect(added).toEqual([{ id: 'preset:select:$host', ...select('$host') }])

        const filters = [...board, ...added]
        const values = presetValues(mobile, filters, kinds)
        expect(values).toEqual({ device: ['Mobile'], browser: undefined, 'preset:select:$host': ['example.com'] })

        expect(appliedPreset([mobile], filters, values, kinds)).toBe(mobile)
        expect(appliedPreset([mobile], filters, { ...values, browser: ['Chrome'] }, kinds)).toBeUndefined()
    })

    it('still adds preset filters when the board holds a filter whose saved config is invalid', () => {
        const broken: SavedFilter = { id: 'broken', type: 'select', config: null }
        expect(presetFilters([mobile], [broken], kinds).map((filter) => filter.id)).toEqual([
            'preset:select:$device_type',
            'preset:select:$host',
        ])
    })

    it('keeps the same id for a preset filter when the host reorders its presets', () => {
        const other: FilterPreset = {
            key: 'other',
            label: 'Other',
            filters: [{ filter: select('$os'), value: ['iOS'] }],
        }
        const hostId = (presets: FilterPreset[]): string | undefined =>
            presetFilters(presets, board, kinds).find(
                (filter) => filter.config && (filter.config as { key: string }).key === '$host'
            )?.id
        expect(hostId([other, mobile])).toBe(hostId([mobile, other]))
    })

    it('leaves a locked filter alone for a viewer, and still names the applied preset', () => {
        const locked = [{ ...board[0] }, { ...board[1], locked: true }]
        const changes = presetValues(mobile, locked, kinds)
        expect(changes).not.toHaveProperty('browser')
        expect(appliedPreset([mobile], locked, { ...changes, browser: ['Safari'] }, kinds)).toBe(mobile)
    })

    it('keeps the picked date range and still names the applied preset', () => {
        const withTime: SavedFilter[] = [...board, { id: 'time', type: 'time', config: {} }]
        const changes = presetValues(mobile, withTime, kinds)
        expect(changes).not.toHaveProperty('time')
        expect(appliedPreset([mobile], withTime, { ...changes, time: { date_from: '-90d' } }, kinds)).toBe(mobile)
    })
})
