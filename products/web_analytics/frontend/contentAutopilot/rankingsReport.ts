import type { AEOPromptSetRankingsApi, AEORankedBrandApi } from 'products/web_analytics/frontend/generated/api.schemas'

import { shareChange } from './shares'
import { daysFromFirstData } from './visibilityChart'

export interface RankingsChartSeries {
    domain: string
    label: string
    /** Position in the chart palette. It follows the domain and not the rank, so a brand keeps its color when the ranks change. */
    colorIndex: number
    data: number[]
}

export interface RankingsChart {
    labels: string[]
    series: RankingsChartSeries[]
    /** False when no brand has a value on any day, so there is no line to draw. */
    hasData: boolean
}

/** One line per brand over every day of the window, in the order of the brands table. A day without answers is NaN, so the line breaks instead of dropping to 0. */
export function rankingsChart(rankings: AEOPromptSetRankingsApi): RankingsChart {
    const labels: string[] = []
    const day = new Date(`${rankings.window_from}T00:00:00Z`)
    const last = new Date(`${rankings.window_to}T00:00:00Z`)
    while (day <= last) {
        labels.push(day.toISOString().slice(0, 10))
        day.setUTCDate(day.getUTCDate() + 1)
    }
    const visibility = new Map(rankings.daily.map((row) => [`${row.domain}|${row.date}`, row.visibility]))
    // The project's brand first, then competitors by domain, so a brand keeps its color between loads.
    const colorOrder = [...rankings.brands]
        .sort((a, b) => Number(b.is_target) - Number(a.is_target) || a.domain.localeCompare(b.domain))
        .map((brand) => brand.domain)
    const series = rankings.brands.map((brand) => ({
        domain: brand.domain,
        label: brand.domain,
        colorIndex: colorOrder.indexOf(brand.domain),
        data: labels.map((date) => visibility.get(`${brand.domain}|${date}`) ?? NaN),
    }))
    const days = daysFromFirstData(
        labels.length,
        series.map(({ data }) => data)
    )
    return {
        labels: days.map((index) => labels[index]),
        series: series.map((line) => ({ ...line, data: days.map((index) => line.data[index]) })),
        hasData: series.some(({ data }) => data.some(Number.isFinite)),
    }
}

/** The note that replaces the change column when no brand has an earlier period to compare with, or null when the
 *  column has something to show. An empty table needs neither. */
export const rankingsChangeNote = (
    brands: Pick<AEORankedBrandApi, 'visibility' | 'previous_visibility'>[]
): string | null =>
    brands.length === 0 || brands.some((brand) => shareChange(brand.visibility, brand.previous_visibility) !== null)
        ? null
        : 'Change appears once the earlier period has enough answers.'
