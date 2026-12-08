import { renderHook, waitFor } from '@testing-library/react'
import posthog from 'posthog-js'

import type { TaxonomyKind } from './taxonomy'
import { clearTaxonomyCache, useTaxonomy } from './useTaxonomy'

const EVENT_KIND: TaxonomyKind = {
    id: 'event',
    label: 'Event properties',
    shortLabel: 'Event',
    load: async (search) => ({ items: [{ key: `${search}match`, label: `${search}match` }], total: 7 }),
    loadSeen: async () => [{ key: 'seen', label: 'seen', share: 0.5 }],
}
const KINDS = [EVENT_KIND]

describe('useTaxonomy', () => {
    beforeEach(() => clearTaxonomyCache())

    it('reports each list load with its phase and whether the cache answered it', async () => {
        const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)
        const loads = (): Record<string, unknown>[] =>
            captureSpy.mock.calls.filter(([event]) => event === 'taxonomy list loaded').map(([, props]) => props!)

        const first = renderHook(({ search }) => useTaxonomy(KINDS, search, 'team'), {
            initialProps: { search: '' },
        })
        await waitFor(() => expect(first.result.current.states.event.seenLoading).toBe(false))
        first.rerender({ search: 'pa' })
        await waitFor(() => expect(first.result.current.states.event.searched).toHaveLength(1))
        first.unmount()
        renderHook(() => useTaxonomy(KINDS, '', 'team'))

        expect(loads()).toEqual([
            expect.objectContaining({
                picker: 'dashboards_v2',
                kind: 'event',
                phase: 'open',
                cache: 'miss',
                result_size: '1-9',
            }),
            expect.objectContaining({ phase: 'coverage', cache: 'miss', result_size: '1-9' }),
            expect.objectContaining({ phase: 'search', cache: 'miss' }),
            expect.objectContaining({ phase: 'open', cache: 'hit', time_to_see_data_ms: 0 }),
            expect.objectContaining({ phase: 'coverage', cache: 'hit' }),
        ])
        captureSpy.mockRestore()
    })
})
