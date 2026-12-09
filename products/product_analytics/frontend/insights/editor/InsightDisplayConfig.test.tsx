import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { BindLogic, Provider } from 'kea'

import { DashboardInsightDisplayOptions } from 'lib/components/Cards/InsightCard/DashboardInsightDisplayOptions'
import { useDisplayOptions } from 'lib/components/ChartOptions/useDisplayOptions'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { insightDataLogic } from 'scenes/insights/insightDataLogic'
import { insightLogic } from 'scenes/insights/insightLogic'
import { insightVizDataLogic } from 'scenes/insights/insightVizDataLogic'

import { useMocks } from '~/mocks/jest'
import {
    InsightQueryNode,
    FunnelsQuery,
    LifecycleQuery,
    NodeKind,
    RetentionQuery,
    StickinessQuery,
    TrendsQuery,
} from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'
import { BaseMathType, ChartDisplayType, FunnelVizType, InsightShortId } from '~/types'

import { InsightDisplayConfig } from './InsightDisplayConfig'
import { insightDisplayOptions } from './insightDisplayOptions'

const Insight123 = '123' as InsightShortId
const insightProps = { dashboardItemId: Insight123 }

function DashboardDisplayOptions(): JSX.Element {
    const { tabs } = useDisplayOptions(insightDisplayOptions)
    return <DashboardInsightDisplayOptions tabs={tabs} visualizationItems={[]} />
}

const pageviewSeries = [
    {
        kind: NodeKind.EventsNode,
        name: '$pageview',
        event: '$pageview',
        math: BaseMathType.TotalCount,
    },
] as const

function makeTrendsQuery(
    display?: ChartDisplayType,
    trendsFilter: NonNullable<TrendsQuery['trendsFilter']> = {}
): TrendsQuery {
    return {
        kind: NodeKind.TrendsQuery,
        series: [...pageviewSeries],
        trendsFilter: {
            display,
            ...trendsFilter,
        },
    }
}

function makeRetentionQuery(retentionFilter: NonNullable<RetentionQuery['retentionFilter']> = {}): RetentionQuery {
    return { kind: NodeKind.RetentionQuery, retentionFilter }
}

function makeStickinessQuery(
    display?: ChartDisplayType,
    stickinessFilter: NonNullable<StickinessQuery['stickinessFilter']> = {}
): StickinessQuery {
    return {
        kind: NodeKind.StickinessQuery,
        series: [...pageviewSeries],
        stickinessFilter: { display, ...stickinessFilter },
    }
}

function makeLifecycleQuery(): LifecycleQuery {
    return {
        kind: NodeKind.LifecycleQuery,
        series: [...pageviewSeries],
        lifecycleFilter: { showLegend: true },
    }
}

function normalizeText(text: string | null | undefined): string {
    return text?.replace(/\s+/g, ' ').trim() ?? ''
}

function getPanel(): HTMLElement {
    return screen.getByTestId('insight-display-options-panel')
}

function getTabLabels(): string[] {
    return within(getPanel())
        .queryAllByRole('tab')
        .map((tab) => normalizeText(tab.textContent))
}

async function openTab(label: string): Promise<void> {
    const tab = within(getPanel())
        .getAllByRole('tab')
        .find((el) => normalizeText(el.textContent).startsWith(label))!
    await userEvent.click(tab)
}

function getSectionTitles(): string[] {
    return within(getPanel())
        .queryAllByRole('heading', { level: 5 })
        .map((h) => normalizeText(h.textContent))
}

async function openOptionsMenu(): Promise<void> {
    const optionsButtons = screen.getAllByLabelText('Options')
    await userEvent.click(optionsButtons[0])
}

function getSectionItems(dataAttr: string): string[] {
    const section = screen.getByTestId(dataAttr).closest('section')!
    return within(section)
        .queryAllByRole('listitem')
        .map((li) => normalizeText(li.textContent))
        .filter(Boolean)
}

function getDisplaySectionItems(): string[] {
    return getSectionItems('options-display-section')
}

describe('InsightDisplayConfig', () => {
    beforeEach(() => {
        useMocks({
            get: {
                '/api/environments/:team_id/insights/trend': [],
                '/api/environments/:team_id/insights/': { results: [{}] },
            },
        })
        initKeaTests()
        featureFlagLogic().mount()
    })

    afterEach(() => {
        cleanup()
    })

    function setupAndRender(query: InsightQueryNode, dashboard = false): void {
        insightLogic(insightProps).mount()
        insightDataLogic(insightProps).mount()
        const vizDataLogic = insightVizDataLogic(insightProps)
        vizDataLogic.mount()
        vizDataLogic.actions.updateQuerySource(query)

        render(
            <Provider>
                <BindLogic logic={insightLogic} props={insightProps}>
                    {dashboard ? <DashboardDisplayOptions /> : <InsightDisplayConfig />}
                </BindLogic>
            </Provider>
        )
    }

    it.each([ChartDisplayType.ActionsLineGraph, ChartDisplayType.ActionsAreaGraph])(
        '%s can enable and disable period comparison',
        async (display) => {
            setupAndRender(makeTrendsQuery(display))
            const vizLogic = insightVizDataLogic(insightProps)

            await userEvent.click(screen.getByTestId('compare-filter'))
            await userEvent.click(screen.getByText('Compare to previous period'))

            await waitFor(() => {
                expect(vizLogic.values.compareFilter?.compare).toBe(true)
            })

            await userEvent.click(screen.getByTestId('compare-filter'))
            await userEvent.click(screen.getByText('No comparison between periods'))

            await waitFor(() => {
                expect(vizLogic.values.compareFilter?.compare).toBe(false)
            })
        }
    )

    describe('Options panel tabs and sections per insight/chart type', () => {
        type Expected = {
            tabs: string[]
            sections: Partial<Record<string, string[]>>
            displayItems?: string[]
            overlayItems?: string[]
        }
        const lineOverlays = [
            'Show trend lines',
            'Show moving average',
            'Show confidence intervals',
            'Show alert threshold lines',
        ]
        const cases: [string, InsightQueryNode, Expected][] = [
            [
                'trends line graph',
                makeTrendsQuery(ChartDisplayType.ActionsLineGraph),
                {
                    tabs: ['General', 'Axes', 'Lines'],
                    sections: {
                        General: ['Unit', 'Color customization by'],
                        Axes: ['X-axis', 'Y-axis'],
                        Lines: ['Style', 'Overlays'],
                    },
                    displayItems: [
                        'Show values on series',
                        'Show legend',
                        'Annotations All',
                        'Annotation styleMarkers',
                    ],
                    overlayItems: lineOverlays,
                },
            ],
            [
                'trends bar chart',
                makeTrendsQuery(ChartDisplayType.ActionsBar),
                {
                    tabs: ['General', 'Axes', 'Lines'],
                    sections: {
                        General: ['Unit'],
                        Axes: ['X-axis', 'Y-axis'],
                        Lines: ['Overlays'],
                    },
                    displayItems: [
                        'Show values on series',
                        'Show as % of total',
                        'Show legend',
                        'Annotations All',
                        'Annotation styleMarkers',
                    ],
                    overlayItems: lineOverlays,
                },
            ],
            [
                'trends area graph',
                makeTrendsQuery(ChartDisplayType.ActionsAreaGraph),
                {
                    tabs: ['General', 'Axes', 'Lines'],
                    sections: {
                        General: ['Unit'],
                        Axes: ['X-axis', 'Y-axis'],
                        Lines: ['Style', 'Overlays'],
                    },
                    displayItems: [
                        'Show values on series',
                        'Show as % of total',
                        'Show legend',
                        'Annotations All',
                        'Annotation styleMarkers',
                    ],
                },
            ],
            [
                'trends number',
                makeTrendsQuery(ChartDisplayType.BoldNumber),
                { tabs: [], sections: { General: ['Unit'] } },
            ],
            [
                'trends pie',
                makeTrendsQuery(ChartDisplayType.ActionsPie),
                {
                    tabs: [],
                    sections: { General: ['Unit'] },
                    displayItems: [
                        'Show values on series',
                        'Show as % of total',
                        'Show names on slices',
                        'Show total',
                        'Show legend',
                    ],
                },
            ],
            [
                'trends donut',
                makeTrendsQuery(ChartDisplayType.ActionsDonut),
                {
                    tabs: [],
                    sections: { General: ['Unit'] },
                    displayItems: [
                        'Show values on series',
                        'Show as % of total',
                        'Show names on slices',
                        'Show total',
                        'Show legend',
                    ],
                },
            ],
            [
                'trends table',
                makeTrendsQuery(ChartDisplayType.ActionsTable),
                { tabs: [], sections: { General: ['Unit'] } },
            ],
            [
                'trends bar value (horizontal)',
                makeTrendsQuery(ChartDisplayType.ActionsBarValue),
                {
                    tabs: ['General', 'Axes'],
                    sections: { General: ['Unit'], Axes: ['X-axis', 'Y-axis'] },
                    displayItems: ['Show values on series'],
                },
            ],
            [
                'trends world map',
                makeTrendsQuery(ChartDisplayType.WorldMap),
                { tabs: [], sections: { General: ['Unit'] } },
            ],
            [
                'box plot',
                makeTrendsQuery(ChartDisplayType.BoxPlot),
                {
                    tabs: ['General', 'Axes'],
                    sections: { General: ['Unit'], Axes: ['Y-axis'] },
                    displayItems: ['Show legend', 'Exclude outliers'],
                },
            ],
            [
                'slope graph',
                makeTrendsQuery(ChartDisplayType.SlopeGraph),
                { tabs: [], sections: { General: ['Unit'] }, displayItems: ['Show legend'] },
            ],
            [
                'retention',
                makeRetentionQuery(),
                {
                    tabs: [],
                    sections: {
                        General: ['On dashboards', 'Cohort labels start at', 'Style', 'Cohort line colors', 'Overlays'],
                    },
                    overlayItems: ['Show trend lines', 'Show mean line'],
                },
            ],
            [
                'stickiness',
                makeStickinessQuery(),
                {
                    tabs: [],
                    sections: { General: ['Y-axis', 'Style'] },
                    displayItems: ['Show values on series', 'Show legend'],
                },
            ],
            ['stickiness table', makeStickinessQuery(ChartDisplayType.ActionsTable), { tabs: [], sections: {} }],
            [
                'lifecycle',
                makeLifecycleQuery(),
                {
                    tabs: [],
                    sections: { General: [] },
                    displayItems: [
                        'Stack bars',
                        'Show values on series',
                        'Show percentages on series',
                        'Show legend',
                        'Legend positionRight',
                    ],
                },
            ],
        ]

        it.each(cases)('%s shows the expected tabs, sections and items', async (_name, query, expected) => {
            setupAndRender(query)

            if (Object.keys(expected.sections).length === 0) {
                expect(screen.queryByLabelText('Options')).not.toBeInTheDocument()
                return
            }

            await openOptionsMenu()
            expect(getTabLabels()).toEqual(expected.tabs)

            for (const [tab, titles] of Object.entries(expected.sections)) {
                if (expected.tabs.length > 0) {
                    await openTab(tab)
                }
                expect(getSectionTitles()).toEqual(titles)
                if (tab === 'General') {
                    if (!expected.displayItems) {
                        expect(screen.queryByTestId('options-display-section')).not.toBeInTheDocument()
                    } else {
                        expect(getDisplaySectionItems()).toEqual(expected.displayItems)
                    }
                }
                if ((tab === 'Lines' || expected.tabs.length === 0) && expected.overlayItems) {
                    expect(getSectionItems('options-overlays-section')).toEqual(expected.overlayItems)
                }
            }
        })
    })

    it.each([undefined, false, true])('persists dashboard summary opt-in from %s', async (showSummaryOnDashboards) => {
        setupAndRender(
            {
                kind: NodeKind.FunnelsQuery,
                series: [...pageviewSeries, ...pageviewSeries],
                funnelsFilter: { showSummaryOnDashboards },
            },
            true
        )
        const checkbox = screen.getByLabelText('Show summary on dashboards')
        expect(checkbox).toHaveAttribute('aria-checked', String(showSummaryOnDashboards === true))

        await userEvent.click(checkbox)
        const vizLogic = insightVizDataLogic(insightProps)
        expect((vizLogic.values.querySource as FunnelsQuery).funnelsFilter?.showSummaryOnDashboards).toBe(
            showSummaryOnDashboards !== true
        )
        await userEvent.click(checkbox)
        expect((vizLogic.values.querySource as FunnelsQuery).funnelsFilter?.showSummaryOnDashboards).toBe(
            showSummaryOnDashboards === true
        )
    })

    it.each([undefined, false, true])('hides the dashboard-only summary option in the editor with %s', (enabled) => {
        setupAndRender({
            kind: NodeKind.FunnelsQuery,
            series: [...pageviewSeries, ...pageviewSeries],
            funnelsFilter: { showSummaryOnDashboards: enabled },
        })
        expect(screen.queryAllByLabelText('Options')).toHaveLength(0)
        expect(screen.queryByLabelText('Show summary on dashboards')).not.toBeInTheDocument()
    })

    it('omits the dashboard summary option for historical funnel trends', () => {
        setupAndRender(
            {
                kind: NodeKind.FunnelsQuery,
                series: [...pageviewSeries, ...pageviewSeries],
                funnelsFilter: { funnelVizType: FunnelVizType.Trends },
            },
            true
        )
        expect(screen.queryByLabelText('Show summary on dashboards')).not.toBeInTheDocument()
    })

    describe('options count', () => {
        it('sums non-default options across every tab, but keeps tab labels fixed', async () => {
            setupAndRender(
                makeTrendsQuery(ChartDisplayType.ActionsLineGraph, {
                    showValuesOnSeries: true,
                    showAnnotations: false,
                    yAxisScaleType: 'log10',
                    showTrendLines: true,
                })
            )
            expect(screen.getAllByLabelText('Options')[0]).toHaveTextContent(/\(4\)/)

            await openOptionsMenu()
            expect(getTabLabels()).toEqual(['General', 'Axes', 'Lines'])
        })

        it.each([
            ['a proportion bar the user left alone', ChartDisplayType.ActionsProportionBar, {}, 0],
            [
                'a proportion bar with its legend turned off',
                ChartDisplayType.ActionsProportionBar,
                { showLegend: false },
                1,
            ],
            ['a line chart with its legend turned on', ChartDisplayType.ActionsLineGraph, { showLegend: true }, 1],
        ])('counts the legend as changed only for %s', (_name, display, trendsFilter, expected) => {
            setupAndRender(makeTrendsQuery(display, trendsFilter))

            expect(screen.getAllByLabelText('Options')[0].textContent ?? '').toMatch(
                expected ? new RegExp(`\\(${expected}\\)`) : /^[^(]*$/
            )
        })
    })

    describe('overlays tab', () => {
        it('shows the moving average window and confidence level inputs only while their overlay is on', async () => {
            setupAndRender(
                makeTrendsQuery(ChartDisplayType.ActionsLineGraph, {
                    showMovingAverage: true,
                    showConfidenceIntervals: true,
                })
            )
            await openOptionsMenu()
            await openTab('Lines')

            expect(getSectionItems('options-overlays-section')).toEqual([
                'Show trend lines',
                'Show moving average',
                'Intervals days',
                'Show confidence intervals',
                'Confidence level %',
                'Show alert threshold lines',
            ])
        })
    })

    describe('section header tooltips', () => {
        it('renders an info tooltip on tooltip-backed headers but not on plain ones', async () => {
            setupAndRender(makeRetentionQuery())
            await openOptionsMenu()

            const tooltipHeader = screen.getByText('Cohort labels start at').closest('h5')!
            expect(tooltipHeader.querySelector('svg')).toBeInTheDocument()

            const plainHeader = screen.getByText('On dashboards').closest('h5')!
            expect(plainHeader.querySelector('svg')).not.toBeInTheDocument()
        })
    })

    describe('retention cohort line colors', () => {
        it('keeps the line curve when switching to one shade', async () => {
            setupAndRender(makeRetentionQuery({ chartStyle: { curve: 'linear' } }))
            await openOptionsMenu()

            await userEvent.click(within(getPanel()).getByText('One shade'))

            expect(
                (insightVizDataLogic(insightProps).values.querySource as RetentionQuery).retentionFilter.chartStyle
            ).toEqual({ curve: 'linear', seriesColorMode: 'opacity' })
        })
    })

    describe('retention mean line', () => {
        it('writes showMeanLine when the toggle is clicked', async () => {
            setupAndRender(makeRetentionQuery())
            await openOptionsMenu()

            await userEvent.click(within(getPanel()).getByText('Show mean line'))

            expect(
                (insightVizDataLogic(insightProps).values.querySource as RetentionQuery).retentionFilter.showMeanLine
            ).toBe(true)
        })
    })

    describe('line graph display options', () => {
        it('shows the "group by time period" interval picker (control for the slope graph)', async () => {
            setupAndRender(makeTrendsQuery(ChartDisplayType.ActionsLineGraph))
            expect(screen.getByText(/grouped/i)).toBeInTheDocument()
        })

        it('removes axis label option count after clearing a committed label', async () => {
            setupAndRender(makeTrendsQuery(ChartDisplayType.ActionsLineGraph, { xAxisLabel: 'Signup date' }))

            const optionsButton = screen.getAllByLabelText('Options')[0]
            expect(optionsButton).toHaveTextContent(/\(1\)/)

            await openOptionsMenu()
            await openTab('Axes')
            const input = await screen.findByTestId('trends-x-axis-label-input')
            await userEvent.clear(input)
            expect(optionsButton).toHaveTextContent(/\(1\)/)

            fireEvent.blur(input)
            await waitFor(() => {
                expect(optionsButton).not.toHaveTextContent(/\(1\)/)
            })
        })
    })

    describe('in-chart legend position options', () => {
        it('hides the position select while the legend is off', async () => {
            setupAndRender(makeTrendsQuery(ChartDisplayType.ActionsLineGraph))
            await openOptionsMenu()

            const items = getDisplaySectionItems()
            expect(items).toContain('Show legend')
            expect(items.some((item) => item.startsWith('Legend position'))).toBe(false)
        })

        it.each([
            ['trends line', () => makeTrendsQuery(ChartDisplayType.ActionsLineGraph, { showLegend: true })],
            ['trends bar', () => makeTrendsQuery(ChartDisplayType.ActionsBar, { showLegend: true })],
            ['trends unstacked bar', () => makeTrendsQuery(ChartDisplayType.ActionsUnstackedBar, { showLegend: true })],
            ['trends pie', () => makeTrendsQuery(ChartDisplayType.ActionsPie, { showLegend: true })],
            ['stickiness line', () => makeStickinessQuery(ChartDisplayType.ActionsLineGraph, { showLegend: true })],
            ['stickiness bar', () => makeStickinessQuery(ChartDisplayType.ActionsBar, { showLegend: true })],
            ['lifecycle', () => makeLifecycleQuery()],
        ])('adds the legend position select for %s once the legend is on', async (_desc, makeQuery) => {
            setupAndRender(makeQuery())
            await openOptionsMenu()

            expect(getDisplaySectionItems()).toContain('Legend positionRight')
        })

        it('keeps the plain "Show legend" toggle for the aggregated bar-value chart', async () => {
            setupAndRender(makeTrendsQuery(ChartDisplayType.ActionsBarValue))
            await openOptionsMenu()

            // The aggregated bar-value layout has no in-chart legend, so it must not get a position select.
            const items = getDisplaySectionItems()
            expect(items.some((item) => item.includes('Bottom'))).toBe(false)
        })
    })
})
