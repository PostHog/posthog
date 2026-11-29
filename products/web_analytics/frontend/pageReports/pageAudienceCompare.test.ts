import { NodeKind, WebAgentAnalyticsQueryType, WebPageDirectoryQuery } from '~/queries/schema/schema-general'

import {
    buildPageAudienceCompareQuery,
    formatAgentsPerHumanView,
    notFoundPathUrl,
    parseAgentNotFoundPaths,
    parsePageAudienceCompare,
} from './pageAudienceCompare'

const PAGE_COLUMNS = [
    'page',
    'human_visitors',
    'human_views',
    'agent_clients',
    'agent_requests',
    'agent_families',
    'agent_names',
    'agent_md_requests',
    'agent_not_found',
    'agent_errors',
    'human_visitors_prev',
    'human_views_prev',
    'agent_clients_prev',
    'agent_requests_prev',
]

describe('pageAudienceCompare', () => {
    it('scopes the query to the report page and keeps the report filters', () => {
        const baseQuery: WebPageDirectoryQuery = {
            kind: NodeKind.WebPageDirectoryQuery,
            dateRange: { date_from: '-7d' },
            compareFilter: { compare: true },
            filterTestAccounts: true,
            doPathCleaning: true,
            properties: [],
        }

        const query = buildPageAudienceCompareQuery(
            baseQuery,
            'docs.example.com/docs/start',
            WebAgentAnalyticsQueryType.PageNotFoundPaths
        )

        expect(query).toMatchObject({
            kind: NodeKind.WebAgentAnalyticsQuery,
            queryType: WebAgentAnalyticsQueryType.PageNotFoundPaths,
            pageKeys: ['docs.example.com/docs/start'],
            dateRange: { date_from: '-7d' },
            compareFilter: { compare: true },
            filterTestAccounts: true,
            doPathCleaning: true,
        })
    })

    it.each([
        {
            name: 'a page with traffic, compared to the previous period',
            results: [
                ['docs.example.com/docs/start', 40, 52, 9, 610, 3, ['ChatGPT', 'Claude'], 30, 4, 5, 32, 47, 6, 400],
            ],
            hasPrevious: true,
            expected: {
                humanVisitors: { current: 40, previous: 32 },
                agentRequests: { current: 610, previous: 400 },
                agentNames: ['ChatGPT', 'Claude'],
                agentNotFound: 4,
                ratio: '12',
            },
        },
        {
            name: 'a page with traffic only in the previous period',
            results: [['docs.example.com/docs/start', 0, 0, 0, 0, 0, [], 0, 0, 0, 30, 30, 12, 400]],
            hasPrevious: true,
            expected: {
                humanVisitors: { current: 0, previous: 30 },
                agentRequests: { current: 0, previous: 400 },
                agentNames: [],
                agentNotFound: 0,
                ratio: null,
            },
        },
        {
            name: 'a page with no traffic in either period returns no row',
            results: [],
            hasPrevious: true,
            expected: {
                humanVisitors: { current: 0, previous: 0 },
                agentRequests: { current: 0, previous: 0 },
                agentNames: [],
                agentNotFound: 0,
                ratio: null,
            },
        },
        {
            name: 'no comparison period',
            results: [['docs.example.com/docs/start', 10, 12, 1, 7, 1, ['Claude'], 0, 0, 0, 0, 0, 0, 0]],
            hasPrevious: false,
            expected: {
                humanVisitors: { current: 10, previous: null },
                agentRequests: { current: 7, previous: null },
                agentNames: ['Claude'],
                agentNotFound: 0,
                ratio: '0.6',
            },
        },
    ])('parses $name', ({ results, hasPrevious, expected }) => {
        const { ratio, ...fields } = expected

        const compare = parsePageAudienceCompare({ columns: PAGE_COLUMNS, results }, hasPrevious)

        expect(compare).toMatchObject(fields)
        expect(formatAgentsPerHumanView(compare)).toEqual(ratio)
    })

    it('parses not found paths by column name', () => {
        const rows = parseAgentNotFoundPaths({
            columns: ['path', 'agent_not_found', 'agent_families', 'agent_names', 'human_not_found', 'last_seen'],
            results: [['/docs/start.md', 12, 2, ['ChatGPT', 'Claude'], 0, '2026-08-10T12:00:00Z']],
        })

        expect(rows).toEqual([
            {
                path: '/docs/start.md',
                agentRequests: 12,
                agentFamilies: 2,
                agentNames: ['ChatGPT', 'Claude'],
                humanRequests: 0,
                lastSeen: '2026-08-10T12:00:00Z',
            },
        ])
    })

    it.each([
        { host: 'docs.example.com', path: '/docs/start.md', expected: 'https://docs.example.com/docs/start.md' },
        { host: 'docs.example.com@evil.example', path: '/docs/start.md', expected: null },
        { host: 'docs.example.com', path: '@evil.example/x', expected: null },
        { host: null, path: '/docs/start.md', expected: null },
    ])('links a 404 path only on the page host ($host, $path)', ({ host, path, expected }) => {
        expect(notFoundPathUrl(host, path)).toEqual(expected)
    })
})
