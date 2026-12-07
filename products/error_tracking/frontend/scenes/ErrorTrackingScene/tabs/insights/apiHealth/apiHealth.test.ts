import { PropertyOperator } from '~/types'

import {
    buildEndpoints,
    endpointFilters,
    EndpointSummaryRow,
    parseEndpointSeriesRows,
    parseEndpointSummaryRows,
    routeToPathRegex,
} from './apiHealth'

const BUCKET_KEYS = ['2026-06-01 00:00:00', '2026-06-02 00:00:00']

function summaryRow(method: string, route: string, exceptions: number, previousExceptions: number): unknown[] {
    return [method, route, 0, exceptions, previousExceptions, 1, 1, '']
}

describe('apiHealth', () => {
    it.each([
        ['/api/orders/:id/', '/api/orders/123/', true],
        ['/api/orders/:id/', '/api/orders/123/items/', false],
        ['/api/orders/:id/', '/api/orders/', false],
        ['/api/v1.2/search/', '/api/v1x2/search/', false],
        ['/api/v1.2/search/', '/api/v1.2/search/', true],
    ])('route %s matches path %s: %s', (route, path, matches) => {
        expect(new RegExp(routeToPathRegex(route)).test(path)).toBe(matches)
    })

    it('matches a rebuilt route against the raw path, and a framework route as reported', () => {
        expect(endpointFilters({ method: 'GET', route: '/orders/:id/', fromTemplate: false })).toEqual([
            { key: '$request_method', value: 'GET' },
            { key: '$request_path', value: '^/orders/[^/]+/$', operator: PropertyOperator.Regex },
        ])
        expect(endpointFilters({ method: 'GET', route: '/orders/<int:id>', fromTemplate: true })).toEqual([
            { key: '$request_method', value: 'GET' },
            { key: '$request_route', value: '/orders/<int:id>' },
        ])
    })

    it('keeps an endpoint the series query missed, and marks one with no previous exceptions as new', () => {
        const summary: EndpointSummaryRow[] = parseEndpointSummaryRows([
            summaryRow('GET', '/api/search/', 4, 8),
            summaryRow('POST', '/api/orders/', 10, 0),
        ])
        const series = parseEndpointSeriesRows(
            [
                [
                    'POST',
                    '/api/orders/',
                    [
                        ['2026-06-02 00:00:00', 8],
                        ['2026-06-01 00:00:00', 2],
                    ],
                ],
            ],
            BUCKET_KEYS
        )

        const endpoints = buildEndpoints(summary, series, BUCKET_KEYS.length)

        expect(endpoints.map(({ method, route, counts, changePct }) => ({ method, route, counts, changePct }))).toEqual(
            [
                { method: 'POST', route: '/api/orders/', counts: [2, 8], changePct: null },
                { method: 'GET', route: '/api/search/', counts: [0, 0], changePct: -50 },
            ]
        )
    })
})
