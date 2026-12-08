import { FEATURE_FLAGS } from 'lib/constants'

import { ChartDisplayType } from '~/types'

import {
    type DashboardDocument,
    GRID,
    type TilePlace,
} from 'products/dashboards_v2/frontend/dashboard/document/dashboardTypes'
import { COMPARE_FILTER_TYPE } from 'products/dashboards_v2/frontend/filters/compare/compareFilterSpec'

import { HOME_TAB_DEFAULT_DATE_RANGE, type HomeTabMetricKey } from './homeTabDefaultLogic'
import {
    type HomeTabChartOption,
    getHomeTabAudienceOptions,
    getHomeTabBreakdownOptions,
    getHomeTabChartOptions,
    getHomeTabStatQueries,
} from './homeTabDefaultTiles'

type Tile = Extract<DashboardDocument['tabs'][number], { tiles: unknown }>['tiles'][number]

const STAT_ROWS = 8
const CHART_ROWS = 14

const STAT_FORMATS: Partial<Record<HomeTabMetricKey, 'duration'>> = {
    session_duration: 'duration',
}

function chartTile(option: HomeTabChartOption, place: TilePlace, vizType: string): Tile {
    return {
        id: option.key,
        place,
        panel: {
            type: 'chart',
            title: option.title,
            description: option.description,
            config: { query: { language: 'query', query: option.query.source }, viz: { type: vizType } },
        },
    }
}

function section(id: string, y: number, title: string, tiles: Tile[], description?: string): Tile {
    return {
        id,
        place: { x: 0, y, w: 24, h: GRID.collapsedSectionRows + CHART_ROWS },
        panel: {
            type: 'section',
            title,
            tiles,
            ...(description ? { description, appearance: { description: 'below' } } : {}),
        },
    }
}

function byKey(options: HomeTabChartOption[], key: string): HomeTabChartOption {
    const option = options.find((candidate) => candidate.key === key)
    if (!option) {
        throw new Error(`Home chart ${key} does not exist`)
    }
    return option
}

export function getHomeTabDashboardV2(): DashboardDocument {
    const dateRange = HOME_TAB_DEFAULT_DATE_RANGE
    const charts = getHomeTabChartOptions(dateRange, false)
    const breakdowns = getHomeTabBreakdownOptions(dateRange)
    const audience = getHomeTabAudienceOptions(dateRange)

    // Average DAU sits beside the Daily active users chart, so the other four stats fill the top row.
    const allStats = getHomeTabStatQueries(dateRange, false)
    const stats = allStats.filter(({ key }) => key !== 'daily_active_users')
    const averageDau = allStats.find(({ key }) => key === 'daily_active_users')
    const statTile = (stat: (typeof allStats)[number], place: TilePlace): Tile => {
        const format = STAT_FORMATS[stat.key]
        // The metric display makes the trends runner send each stat's total over the whole range beside its points, so
        // a unique count is not the sum of its days. It also turns compare on unless told not to, and the Compare filter
        // decides that here.
        const query = {
            ...(stat.trendQuery ?? stat.query),
            trendsFilter: { display: ChartDisplayType.Metric, metricShowChange: false },
        }
        return {
            id: `stat-${stat.key}`,
            place,
            panel: {
                type: 'chart',
                title: stat.title,
                config: {
                    query: { language: 'query', query },
                    viz: { type: 'metric', options: { summary: 'total', ...(format ? { format } : {}) } },
                },
            },
        }
    }
    const statWidth = 24 / stats.length
    const statTiles = stats.map((stat, index) =>
        statTile(stat, { x: index * statWidth, y: 0, w: statWidth, h: STAT_ROWS })
    )

    const dauRow = STAT_ROWS
    const peopleRow = dauRow + CHART_ROWS
    const audienceRow = peopleRow + GRID.collapsedSectionRows + CHART_ROWS
    const retentionRow = audienceRow + GRID.collapsedSectionRows + CHART_ROWS
    const h = CHART_ROWS
    const dauWidth = averageDau ? 18 : 24

    return {
        version: 2,
        title: 'Product analytics overview',
        showFilterBar: true,
        filters: [
            { id: 'time', type: 'time', label: 'Time range', config: { default: { from: 'now-7d', to: 'now' } } },
            // v1 Home shows its compare control beside the date picker, so this one sits on the bar too.
            { id: 'compare', type: COMPARE_FILTER_TYPE, label: 'Compare', placement: 'bar', config: {} },
        ],
        tabs: [
            {
                id: 'overview',
                title: 'Overview',
                tiles: [
                    ...statTiles,
                    chartTile(byKey(charts, 'daily_active_users'), { x: 0, y: dauRow, w: dauWidth, h }, 'line'),
                    ...(averageDau
                        ? [
                              {
                                  id: `stat-${averageDau.key}`,
                                  place: { x: dauWidth, y: dauRow, w: 24 - dauWidth, h },
                                  panel: {
                                      type: 'chart',
                                      title: averageDau.title,
                                      description: averageDau.description,
                                      config: {
                                          query: { language: 'query', query: averageDau.query },
                                          viz: { type: 'metric', options: { summary: 'average' } },
                                      },
                                  },
                              } satisfies Tile,
                          ]
                        : []),
                    section(
                        'what-people-do',
                        peopleRow,
                        'What people do',
                        [
                            chartTile(byKey(breakdowns, 'top_pages'), { x: 0, y: 0, w: 8, h }, 'bar-list'),
                            chartTile(byKey(breakdowns, 'top_screens'), { x: 8, y: 0, w: 8, h }, 'bar-list'),
                            chartTile(byKey(breakdowns, 'top_events'), { x: 16, y: 0, w: 8, h }, 'bar-list'),
                        ],
                        'Most common content and events in this period'
                    ),
                    section('your-audience', audienceRow, 'Your audience', [
                        chartTile(byKey(audience, 'users_by_country'), { x: 0, y: 0, w: 16, h }, 'world-map'),
                        chartTile(byKey(audience, 'sessions_by_device'), { x: 16, y: 0, w: 8, h }, 'pie'),
                    ]),
                    chartTile(byKey(charts, 'retention'), { x: 0, y: retentionRow, w: 24, h }, 'retention-grid'),
                ],
            },
        ],
    }
}

// The v2 query endpoint also checks `dashboard-v2` and `dashboard-v2-users`, so Home needs all three or every tile errors.
export function homeTabDashboardV2Enabled(featureFlags: Record<string, unknown>): boolean {
    return Boolean(
        featureFlags[FEATURE_FLAGS.PRODUCT_ANALYTICS_HOME_TAB_DASHBOARD_V2] &&
        featureFlags[FEATURE_FLAGS.DASHBOARD_V2] &&
        featureFlags[FEATURE_FLAGS.DASHBOARD_V2_USERS]
    )
}
