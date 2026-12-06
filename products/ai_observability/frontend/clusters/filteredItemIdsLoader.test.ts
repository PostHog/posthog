import api from 'lib/api'

import { AnyPropertyFilter, PropertyFilterType, PropertyOperator } from '~/types'

import { loadFilterMatchedItemIds } from './filteredItemIdsLoader'
import { ClusteringLevel } from './types'

jest.mock('lib/api')

const mockApi = api as jest.Mocked<typeof api>

const personFilter: AnyPropertyFilter = {
    type: PropertyFilterType.Person,
    key: 'email',
    operator: PropertyOperator.IContains,
    value: 'example.com',
}

function callLoader(
    overrides: Partial<Parameters<typeof loadFilterMatchedItemIds>[0]> = {}
): ReturnType<typeof loadFilterMatchedItemIds> {
    return loadFilterMatchedItemIds({
        itemIds: ['aaaaaaaa-0000-0000-0000-000000000001'],
        level: 'trace' as ClusteringLevel,
        windowStart: '2026-09-01T00:00:00Z',
        windowEnd: '2026-09-02T00:00:00Z',
        propertyFilters: [personFilter],
        filterTestAccounts: false,
        scene: 'AIObservabilityClusters',
        ...overrides,
    })
}

describe('loadFilterMatchedItemIds', () => {
    beforeEach(() => {
        jest.clearAllMocks()
        mockApi.queryHogQL.mockResolvedValue({ results: [] } as any)
    })

    it('matches a trace on any of its events, not only generations', async () => {
        await callLoader()

        const [query] = mockApi.queryHogQL.mock.calls[0]
        expect(query).toContain('$ai_span')
        expect(query).toContain('$ai_embedding')
        expect(query).toContain('$ai_trace')
        expect(query).toContain("properties.$ai_trace_id IN ['aaaaaaaa-0000-0000-0000-000000000001']")
        expect(query).toContain("parseDateTimeBestEffort('2026-09-01T00:00:00Z') - INTERVAL 7 DAY")
    })

    it('keeps trace ids of any shape and escapes them in the query', async () => {
        await callLoader({ itemIds: ['trace_1', 'conv:abc', "o'brien\\x"] })

        const [query] = mockApi.queryHogQL.mock.calls[0]
        expect(query).toContain("properties.$ai_trace_id IN ['trace_1', 'conv:abc', 'o\\'brien\\\\x']")
    })

    it('matches generation items on the event uuid, which is the id clustering stores', async () => {
        await callLoader({
            level: 'generation' as ClusteringLevel,
            itemIds: ['aaaaaaaa-0000-0000-0000-000000000001', 'not-a-uuid'],
        })

        const [query] = mockApi.queryHogQL.mock.calls[0]
        expect(query).toContain("event = '$ai_generation'")
        expect(query).toContain("uuid IN ['aaaaaaaa-0000-0000-0000-000000000001']")
        expect(query).toContain("parseDateTimeBestEffort('2026-09-01T00:00:00Z') - INTERVAL 7 DAY")
        // Clustering stores the event uuid, not $ai_generation_id.
        expect(query).not.toContain('$ai_generation_id')
    })

    it('includes errors after midnight and excludes events at the cutoff on a daily trace run', async () => {
        await callLoader({ summaryCutoff: '2026-09-02T06:00:00Z' })
        const [query] = mockApi.queryHogQL.mock.calls[0]
        expect(query).toContain("timestamp < parseDateTimeBestEffort('2026-09-02T06:00:00Z')")
        expect(query).not.toContain('INTERVAL 7 DAY')
    })

    it('passes property filters and the test-account toggle to the {filters} placeholder', async () => {
        await callLoader({ filterTestAccounts: true })

        const [query, , options] = mockApi.queryHogQL.mock.calls[0]
        expect(query).toContain('{filters}')
        expect(options?.queryParams?.filters).toEqual({
            properties: [personFilter],
            filterTestAccounts: true,
        })
    })

    it('returns the matched ids', async () => {
        mockApi.queryHogQL.mockResolvedValue({ results: [['trace-a'], ['trace-b']] } as any)

        await expect(callLoader()).resolves.toEqual(new Set(['trace-a', 'trace-b']))
    })

    it.each([
        ['no filters are active', { propertyFilters: [], filterTestAccounts: false }],
        ['the run is an evaluation run', { level: 'evaluation' as ClusteringLevel }],
    ])('skips filtering and queries nothing when %s', async (_name, overrides) => {
        await expect(callLoader(overrides)).resolves.toBeNull()
        expect(mockApi.queryHogQL).not.toHaveBeenCalled()
    })
})
