import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { router } from 'kea-router'

import { sceneLogic } from 'scenes/sceneLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { DataTableNode, DataVisualizationNode, NodeKind } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import { InsightShortId } from '~/types'

import { InsightAsScene } from './InsightAsScene'

const SHORT_ID = 'tbl123' as InsightShortId

describe('InsightAsScene', () => {
    afterEach(cleanup)

    it.each<[string, DataTableNode | DataVisualizationNode]>([
        ['events table', { kind: NodeKind.DataTableNode, source: { kind: NodeKind.EventsQuery, select: ['event'] } }],
        [
            'SQL insight',
            {
                kind: NodeKind.DataVisualizationNode,
                source: { kind: NodeKind.HogQLQuery, query: 'SELECT event FROM events' },
            },
        ],
    ])(
        'refreshes a saved %s from view mode',
        async (_, query) => {
            const refreshTypes: string[] = []
            useMocks({
                get: {
                    '/api/environments/:team_id/insights/': {
                        results: [{ id: 1, short_id: SHORT_ID, saved: true, query }],
                    },
                },
                post: {
                    '/api/environments/:team_id/query/:kind/': async ({ request }) => {
                        refreshTypes.push(((await request.json()) as { refresh: string }).refresh)
                        return [
                            200,
                            {
                                results: [['$pageview']],
                                columns: ['event'],
                                types: ['String'],
                                last_refresh: '2026-01-01',
                            },
                        ]
                    },
                },
            })
            initKeaTests()
            sceneLogic.mount()
            router.actions.push(urls.insightView(SHORT_ID))

            render(<InsightAsScene insightId={SHORT_ID} />)
            const refresh = await screen.findByText('Refresh', undefined, { timeout: 5000 })
            expect(refreshTypes).not.toContain('force_blocking')

            await userEvent.click(refresh)
            await waitFor(() => expect(refreshTypes).toContain('force_blocking'))
        },
        15000
    )
})
