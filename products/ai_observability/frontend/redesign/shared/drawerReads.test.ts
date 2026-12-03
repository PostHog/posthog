import { ApiError } from 'lib/api'
import { urls } from 'scenes/urls'

import type { TracePreviewApi } from '../../generated/api.schemas'
import { makeTraceListItem, makeTracePreview, ready } from '../traces/testFixtures'
import type { CellLoads } from './cellLoads'
import { detailLoadOf, isReportedFailure, scopedTracesHref, tracesToPreview } from './drawerReads'

describe('drawerReads', () => {
    it.each([
        ['a read in flight', null, null, { status: 'loading' }],
        ['a read that answered', 'detail', null, { status: 'ready', value: 'detail' }],
        ['an entity with nothing in the range', null, 'not_found', { status: 'not_found' }],
        ['a failed read', null, 'failed', { status: 'error' }],
    ] as const)('shows %s', (_name, value, failure, expected) => {
        expect(detailLoadOf(value, failure)).toEqual(expected)
    })

    it('links to the traces list scoped to the entity, without the list view or any search', () => {
        const href = scopedTracesHref(
            {
                pathname: urls.aiObservabilityTools(),
                search: '?date_from=-30d&view=failing&tool_search=orders&trace_search=refund',
            },
            { date_from: '-30d', view: 'failing', tool_search: 'orders', trace_search: 'refund' },
            { kind: 'tool', value: 'search_orders' }
        )

        expect(href).toEqual(`${urls.aiObservabilityTraces()}?date_from=-30d&tool=search_orders`)
    })

    it.each([
        ['a failed read', new ApiError('boom', 500), true],
        ['nothing found', new ApiError('missing', 404), false],
        ['an aborted read', new DOMException('Aborted', 'AbortError'), false],
        [
            'a range too long',
            new ApiError('long', 422, undefined, { code: 'range_too_long', detail: 'Pick less.' }),
            false,
        ],
    ])('reports %s: %s', (_name, error, expected) => {
        expect(isReportedFailure(error)).toBe(expected)
    })

    it('previews only the traces with no preview read or in flight', () => {
        const traces = ['trace-1', 'trace-2', 'trace-3', 'trace-4'].map((id) => makeTraceListItem({ id }))
        const previews: CellLoads<TracePreviewApi> = new Map([
            ['trace-1', ready(makeTracePreview('trace-1'))],
            ['trace-2', { status: 'error' }],
            ['trace-4', { status: 'loading' }],
        ])

        expect(tracesToPreview(traces, previews)).toEqual(['trace-2', 'trace-3'])
    })
})
