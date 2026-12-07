import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { cleanup, waitFor } from '@testing-library/react'
import { BindLogic } from 'kea'

import { makeOverlayContext, renderOverlayInChart } from '@posthog/quill-charts/testing'

import { insightLogic } from 'scenes/insights/insightLogic'

import { useMocks } from '~/mocks/jest'
import { InsightVizNode, NodeKind } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import { buildAnnotation } from '~/test/insight-testing/test-data'
import { InsightLogicProps, InsightShortId } from '~/types'

import { AnnotationsOverlay } from './AnnotationsOverlay'

// Hourly points in Phoenix time, which is UTC-7 all year.
const DATES = ['2022-08-09 20:00:00', '2022-08-09 21:00:00', '2022-08-09 22:00:00', '2022-08-09 23:00:00']
const X_POSITIONS: Record<string, number> = { [DATES[0]]: 100, [DATES[1]]: 200, [DATES[2]]: 300, [DATES[3]]: 400 }
const INSIGHT_SHORT_ID = 'abcdef' as InsightShortId

describe('AnnotationsOverlay', () => {
    afterEach(() => cleanup())

    it('places badges by the project timezone and the insight interval', async () => {
        useMocks({
            get: {
                '/api/projects/:team_id/annotations/': {
                    results: [
                        buildAnnotation({ id: 1, date_marker: '2022-08-10T04:00:00Z' }),
                        buildAnnotation({ id: 2, date_marker: '2022-08-10T05:00:00Z' }),
                    ],
                },
            },
        })
        initKeaTests(true, { ...MOCK_DEFAULT_TEAM, timezone: 'America/Phoenix' })

        const query: InsightVizNode = {
            kind: NodeKind.InsightVizNode,
            source: { kind: NodeKind.TrendsQuery, series: [], interval: 'hour' },
        }
        const insightProps: InsightLogicProps = {
            dashboardItemId: INSIGHT_SHORT_ID,
            doNotLoad: true,
            cachedInsight: { id: 1, short_id: INSIGHT_SHORT_ID, query },
        }

        const { container } = renderOverlayInChart(
            <BindLogic logic={insightLogic} props={insightProps}>
                <AnnotationsOverlay insightNumericId={1} dates={DATES} />
            </BindLogic>,
            makeOverlayContext(
                { x: (label: string) => X_POSITIONS[label], y: (value: number) => value, yTicks: () => [] },
                { labels: DATES }
            )
        )

        // In UTC both annotations fall past the last point and merge. Grouped by day, both fall before the first.
        await waitFor(() => {
            const badges = Array.from(
                container.querySelectorAll<HTMLElement>('[data-attr="hog-chart-annotation-badge"]')
            )
            expect(badges.map((badge) => [badge.textContent, badge.style.left])).toEqual([
                ['1', '200px'],
                ['1', '300px'],
            ])
        })
    })
})
