import type { EndpointResponseApi } from 'products/endpoints/frontend/generated/api.schemas'
import type {
    ExternalDataDestinationApi,
    ExternalDataDestinationStatusEnumApi,
} from 'products/warehouse_sources/frontend/generated/api.schemas'

import type { DataHealthIssueApi } from '../../generated/api.schemas'
import { destinationRows, endpointRows, endpointSavedQueryIds, syncRows, viewRows } from './dataHealthSignals'

function issue(type: string, id: string): DataHealthIssueApi {
    return {
        id,
        name: `${type} ${id}`,
        type,
        status: 'failed',
        error: 'Authentication failed',
        failed_at: '2026-12-01T08:00:00Z',
        url: null,
    }
}

function endpoint(
    id: string,
    { isActive = true, error = '', savedQueryId = null as string | null } = {}
): EndpointResponseApi {
    return {
        id,
        name: `endpoint_${id}`,
        is_active: isActive,
        current_version: 1,
        materialization: {
            name: `endpoint_${id}`,
            enabled: true,
            ready: !error,
            can_materialize: true,
            status: error ? 'Failed' : 'Completed',
            error,
            saved_query_id: savedQueryId,
        },
    } as EndpointResponseApi
}

function destination(id: string, status: ExternalDataDestinationStatusEnumApi): ExternalDataDestinationApi {
    return {
        id,
        name: `Destination ${id}`,
        type: 'Snowflake',
        status,
        latest_error: status === 'healthy' ? null : 'Permission denied',
        latest_error_at: status === 'healthy' ? null : '2026-12-01T08:00:00Z',
    } as ExternalDataDestinationApi
}

const ISSUES = [
    issue('external_data_sync', '1'),
    issue('source', '2'),
    issue('materialized_view', '3'),
    issue('materialized_view', '4'),
    issue('destination', '5'),
    issue('transformation', '6'),
]

describe('dataHealthSignals', () => {
    it('counts syncs and sources only, and gives a source no time because its timestamp is its last edit', () => {
        expect(syncRows(ISSUES).map((row) => [row.key, row.at])).toEqual([
            ['external_data_sync-1', '2026-12-01T08:00:00Z'],
            ['source-2', null],
        ])
    })

    it('lists a failing view that backs an endpoint under endpoints only', () => {
        const endpoints = [endpoint('e1', { error: 'Query timed out', savedQueryId: '3' })]

        expect(viewRows(ISSUES, endpointSavedQueryIds(endpoints)).map((row) => row.key)).toEqual([
            'materialized_view-4',
        ])
        expect(endpointRows(endpoints).map((row) => row.name)).toEqual(['endpoint_e1'])
    })

    it.each([
        ['active with a failed materialization', { isActive: true, error: 'Query timed out' }, true],
        ['active with a completed materialization', { isActive: true, error: '' }, false],
        ['inactive with a failed materialization', { isActive: false, error: 'Query timed out' }, false],
    ])('treats an endpoint that is %s as failing: %s', (_, options, failing) => {
        expect(endpointRows([endpoint('e1', options)])).toHaveLength(failing ? 1 : 0)
    })

    it.each([
        ['healthy', false],
        ['failing', true],
        ['paused', true],
    ] as const)('treats a %s destination as failing: %s', (status, failing) => {
        expect(destinationRows([destination('d1', status)])).toHaveLength(failing ? 1 : 0)
    })
})
