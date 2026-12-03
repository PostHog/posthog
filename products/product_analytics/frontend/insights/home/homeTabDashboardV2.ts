import type { DashboardDocument, TilePlace } from 'products/dashboards_v2/frontend/dashboard/document/dashboardTypes'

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

// The v2 number has no duration format, so the unit goes in the description.
const STAT_DESCRIPTIONS: Partial<Record<HomeTabMetricKey, string>> = {
    session_duration: 'Average session length in seconds.',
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

function byKey(options: HomeTabChartOption[], key: string): HomeTabChartOption {
    const option = options.find((candidate) => candidate.key === key)
    if (!option) {
        throw new Error(`Home chart ${key} does not exist`)
    }
    return option
}

// Retention is left out until a v2 chart can draw a cohort grid.
export function getHomeTabDashboardV2(): DashboardDocument {
    const dateRange = HOME_TAB_DEFAULT_DATE_RANGE
    const charts = getHomeTabChartOptions(dateRange, false)
    const breakdowns = getHomeTabBreakdownOptions(dateRange)
    const audience = getHomeTabAudienceOptions(dateRange)

    // The full-width Daily active users chart already shows Avg. DAU, so four stats fill the row.
    const stats = getHomeTabStatQueries(dateRange, false).filter(({ key }) => key !== 'daily_active_users')
    const statWidth = 24 / stats.length
    const statTiles: Tile[] = stats.map((stat, index) => {
        const description = STAT_DESCRIPTIONS[stat.key]
        return {
            id: `stat-${stat.key}`,
            place: { x: index * statWidth, y: 0, w: statWidth, h: STAT_ROWS },
            panel: {
                type: 'chart',
                title: stat.title,
                ...(description ? { description } : {}),
                config: { query: { language: 'query', query: stat.query }, viz: { type: 'big-number' } },
            },
        }
    })

    const dauRow = STAT_ROWS
    const rankingRow = dauRow + CHART_ROWS
    const audienceRow = rankingRow + CHART_ROWS
    const h = CHART_ROWS

    return {
        version: 2,
        title: 'Product analytics overview',
        showFilterBar: true,
        filters: [
            { id: 'time', type: 'time', label: 'Time range', config: { default: { from: 'now-7d', to: 'now' } } },
        ],
        tabs: [
            {
                id: 'overview',
                title: 'Overview',
                tiles: [
                    ...statTiles,
                    chartTile(byKey(charts, 'daily_active_users'), { x: 0, y: dauRow, w: 24, h }, 'line'),
                    chartTile(byKey(breakdowns, 'top_pages'), { x: 0, y: rankingRow, w: 8, h }, 'bar-list'),
                    chartTile(byKey(breakdowns, 'top_screens'), { x: 8, y: rankingRow, w: 8, h }, 'bar-list'),
                    chartTile(byKey(breakdowns, 'top_events'), { x: 16, y: rankingRow, w: 8, h }, 'bar-list'),
                    // Dashboards v2 has no world map, so countries show as a ranked list.
                    chartTile(byKey(audience, 'users_by_country'), { x: 0, y: audienceRow, w: 16, h }, 'bar-list'),
                    chartTile(byKey(audience, 'sessions_by_device'), { x: 16, y: audienceRow, w: 8, h }, 'pie'),
                ],
            },
        ],
    }
}
