import { act, renderHook } from '@testing-library/react'
import { z } from 'zod'

import type { SavedFilter } from '../dashboard/document/dashboardTypes'
import { defineFilter } from './filterDefinition'
import { useViewFilters } from './useViewFilters'

const config = z.object({ key: z.string() })
const property = defineFilter({
    type: 'property',
    addFilterOptions: [],
    configSchema: config,
    valueSchema: z.string(),
    fieldOf: ({ key }: z.infer<typeof config>) => key,
    Control: () => null,
})
const kinds = [property]
const allow = ['property']
const browser = { type: 'property', label: 'Browser', config: { key: '$browser' } }
const os = { type: 'property', label: 'OS', config: { key: '$os' } }
const lockedBrowser = { ...browser, id: 'browser', locked: true, value: 'Firefox' }

describe('temporary dashboard filters', () => {
    it('does not change applied filters on add until the user picks a valid value', () => {
        const { result } = renderHook(() => useViewFilters(undefined, kinds, allow))
        const before = result.current.applied
        act(() => {
            result.current.add(browser)
        })
        expect(result.current.applied).toBe(before)
        const [filter] = result.current.definitions
        act(() => result.current.change(filter, ['invalid']))
        expect(result.current.applied).toBe(before)
        act(() => result.current.change(filter, 'Chrome'))
        expect(result.current.applied).toEqual([
            { id: filter.id, type: browser.type, config: browser.config, value: 'Chrome' },
        ])
        act(() => result.current.remove(filter.id))
        expect(result.current.applied).toEqual([])
        expect(result.current.definitions).toEqual([])
    })

    it('does not replace a locked or saved property and only clears its own filters', () => {
        const saved = [lockedBrowser]
        const { result } = renderHook(() => useViewFilters(saved, kinds, allow))
        expect(result.current.add(browser)).toBeUndefined()
        act(() => {
            result.current.add(os)
        })
        expect(result.current.add(os)).toBeUndefined()
        act(() => result.current.change(result.current.definitions[0], 'macOS'))
        expect(result.current.applied).toHaveLength(1)
        act(() => result.current.clear())
        expect(result.current.definitions).toEqual([])
        expect(result.current.applied).toEqual([])
        expect(saved).toEqual([lockedBrowser])
    })

    it('stops applying a personal filter if the dashboard adds the same property', () => {
        const initialProps: { saved?: SavedFilter[] } = {}
        const { result, rerender } = renderHook(({ saved }) => useViewFilters(saved, kinds, allow), {
            initialProps,
        })
        act(() => {
            result.current.add(browser)
        })
        act(() => result.current.change(result.current.definitions[0], 'Chrome'))
        rerender({ saved: [lockedBrowser] })
        expect(result.current.definitions).toEqual([])
        expect(result.current.applied).toEqual([])
    })

    it('applies a filter whose kind has a default value as soon as it is added', () => {
        const cohort = defineFilter({ ...property, type: 'cohort', defaultValue: () => 'in' })
        const { result } = renderHook(() => useViewFilters(undefined, [cohort], ['cohort']))
        let id: string | undefined
        act(() => {
            id = result.current.add({ type: 'cohort', label: 'Paying', config: { key: '42' } })
        })
        expect(result.current.applied).toEqual([{ id, type: 'cohort', config: { key: '42' }, value: 'in' }])
    })

    it('does not accept kinds the host has not opted into', () => {
        const { result } = renderHook(() => useViewFilters(undefined, kinds, undefined))
        expect(result.current.kinds).toEqual([])
        expect(result.current.add(browser)).toBeUndefined()
    })
})
