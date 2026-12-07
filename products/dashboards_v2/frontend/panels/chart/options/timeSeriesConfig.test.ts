import type { Series } from '@posthog/quill-charts'

import { styledSeries, timeSeriesConfig } from './timeSeriesConfig'

describe('timeSeriesConfig', () => {
    const tickFormatter = (value: number): string => `${value} ms`
    const base = {
        xAxis: { timezone: 'UTC' },
        yAxis: [
            { id: 'left', tickFormatter, showGrid: true },
            { id: 'unit-1', showGrid: false },
        ],
        tooltip: { sortedByValue: true },
        legend: true,
        points: 100,
    }

    it("puts the y-axis and grid options on the first axis, and keeps the data's own settings", () => {
        const config = timeSeriesConfig({ yAxis: { scale: 'log', max: 500 }, showGrid: false }, base)
        expect(config.yAxis).toEqual([
            { id: 'left', tickFormatter, showGrid: false, scale: 'log', max: 500 },
            { id: 'unit-1', showGrid: false },
        ])
        expect(config.tooltip).toEqual({ sortedByValue: true })
    })

    it('draws value labels only on a chart small enough to label', () => {
        expect(timeSeriesConfig({ valueLabels: true }, base).valueLabels).toBe(true)
        expect(timeSeriesConfig({ valueLabels: true }, { ...base, points: 1_000_000 }).valueLabels).toBe(false)
    })

    it('hides the legend when it is turned off, or when the data has one series to name', () => {
        expect(timeSeriesConfig({}, base).legend).toEqual({ show: true, position: 'bottom' })
        expect(timeSeriesConfig({ legend: { show: false } }, base).legend?.show).toBe(false)
        expect(timeSeriesConfig({ legend: { show: true } }, { ...base, legend: false }).legend?.show).toBe(false)
    })

    it("sets the line width on every series and keeps a previous period's dashes", () => {
        const series = [
            { key: 'a', label: 'A', data: [1] },
            { key: 'b', label: 'B', data: [1], stroke: { pattern: [4, 4] } },
        ]
        expect(styledSeries(series, { stroke: { width: 1 } }).map((one) => one.stroke)).toEqual([
            { width: 1 },
            { pattern: [4, 4], width: 1 },
        ])
        expect(styledSeries(series, {})).toBe(series)
    })

    it('draws point markers only on a chart small enough to mark', () => {
        const small: Series[] = [{ key: 'a', label: 'A', data: [1, 2] }]
        const huge: Series[] = [{ key: 'a', label: 'A', data: Array.from({ length: 20_001 }, () => 1) }]
        expect(styledSeries(small, { points: { radius: 3 } })[0].points).toEqual({ radius: 3 })
        expect(styledSeries(huge, { points: { radius: 3 } })).toBe(huge)
    })
})
