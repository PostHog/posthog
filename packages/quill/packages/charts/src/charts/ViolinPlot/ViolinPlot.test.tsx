import type { ChartTheme } from '../../core/types'
import { renderChart, waitForChartTooltip } from '../../testing'
import type { ViolinPlotDatum, ViolinPlotSeries } from './types'
import { ViolinPlot } from './ViolinPlot'

const THEME: ChartTheme = {
    colors: ['#1f77b4', '#ff7f0e', '#2ca02c'],
    backgroundColor: '#ffffff',
    gridColor: '#eeeeee',
    crosshairColor: '#888888',
}

const LABELS = ['Mon', 'Tue', 'Wed']

function datum(values: number[] = [10, 20, 30, 40, 50]): ViolinPlotDatum {
    return { values }
}

const TWO_SERIES: ViolinPlotSeries[] = [
    { key: 'a', label: 'A', data: [datum(), datum([5, 15, 25]), datum([30, 40, 50, 60])] },
    { key: 'b', label: 'B', data: [datum([12, 18]), datum([20, 22, 24]), datum([1, 100])] },
]

function rowTexts(tooltip: HTMLElement): string[][] {
    return Array.from(tooltip.querySelectorAll('tr')).map((row) =>
        Array.from(row.children, (cell) => cell.textContent!.trim())
    )
}

describe('ViolinPlot', () => {
    it('spans the y-axis over every observation, not only the medians', () => {
        const series: ViolinPlotSeries[] = [{ key: 'a', label: 'A', data: [datum([0, 5, 210]), datum([10, 220])] }]

        const { chart } = renderChart(<ViolinPlot series={series} labels={['Mon', 'Tue']} theme={THEME} />)

        const ticks = chart.yTicks().map((tick) => parseFloat(tick.replace(/[^\d.-]/g, '')))
        expect(Math.max(...ticks.filter(Number.isFinite))).toBeGreaterThanOrEqual(200)
    })

    it('tolerates null entries and groups without finite values', () => {
        const series: ViolinPlotSeries[] = [{ key: 'a', label: 'A', data: [datum(), null, datum([Number.NaN])] }]

        const { chart } = renderChart(<ViolinPlot series={series} labels={LABELS} theme={THEME} />)

        expect(chart.seriesCount).toBe(1)
    })

    it('leaves values that are not positive out of the tooltip statistics on a log axis', async () => {
        const series: ViolinPlotSeries[] = [{ key: 'a', label: 'A', data: [datum([-1, 0, 10, 100, 1000])] }]
        const { chart } = renderChart(
            <ViolinPlot series={series} labels={['Mon']} theme={THEME} config={{ yScaleType: 'log' }} />
        )

        chart.hoverAtIndex(0)
        const tooltip = await waitForChartTooltip()

        expect(rowTexts(tooltip)).toEqual([
            ['Count', '3'],
            ['Max', '1,000'],
            ['75th percentile', '550'],
            ['Median', '100'],
            ['Mean', '370'],
            ['25th percentile', '55'],
            ['Min', '10'],
        ])
    })

    it('renders a consumer `tooltip` that can read the original observations', async () => {
        const { chart } = renderChart(
            <ViolinPlot
                series={TWO_SERIES}
                labels={LABELS}
                theme={THEME}
                tooltip={(ctx) => (
                    <div data-attr="custom-violin-tooltip">
                        {ctx.label}:{ctx.seriesData[0].series.meta?.datums[ctx.dataIndex]?.values.length}
                    </div>
                )}
            />
        )

        chart.hoverAtIndex(1)
        const tooltip = await waitForChartTooltip()

        expect(tooltip.querySelector('[data-attr="custom-violin-tooltip"]')?.textContent).toBe('Tue:3')
        expect(tooltip.querySelector('table')).toBeNull()
    })

    it('renders one table per series in a grouped tooltip', async () => {
        const { chart } = renderChart(<ViolinPlot series={TWO_SERIES} labels={LABELS} theme={THEME} />)

        chart.hoverAtIndex(0)
        const tooltip = await waitForChartTooltip()

        expect(tooltip.querySelectorAll('table')).toHaveLength(2)
    })
})
