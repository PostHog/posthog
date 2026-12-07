import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

import { ensureJsdom, getChart, hoverAtIndex, hoverUntilTooltip } from '@posthog/quill-charts/testing'

import { AppMetricsTimeSeriesChart } from './AppMetricsTimeSeriesChart'

ensureJsdom()

afterEach(cleanup)

describe('AppMetricsTimeSeriesChart', () => {
    it('distinguishes repeated local hours in the tooltip', async () => {
        const labels = ['2026-11-01T01:00:00-07:00', '2026-11-01T01:00:00-08:00']
        const { container } = render(
            <div className="h-64 w-96">
                <AppMetricsTimeSeriesChart
                    timeSeries={{
                        labels,
                        interval: 'hour',
                        timezone: 'US/Pacific',
                        series: [{ name: 'success', values: [2, 3] }],
                    }}
                />
            </div>
        )
        const chart = getChart(container)

        const tooltip = await hoverUntilTooltip(chart.element, 0, labels.length)
        expect(tooltip).toHaveTextContent('Sun, Nov 1, 01:00 (-07:00)')

        hoverAtIndex(chart.element, 1, labels.length)
        await waitFor(() => expect(tooltip).toHaveTextContent('Sun, Nov 1, 01:00 (-08:00)'))
    })

    it('shows what a series counts when its legend row is hovered', async () => {
        render(
            <div className="h-64 w-96">
                <AppMetricsTimeSeriesChart
                    timeSeries={{
                        labels: ['2026-11-01', '2026-11-02'],
                        interval: 'day',
                        timezone: 'UTC',
                        series: [
                            { name: 'Success', values: [90, 95] },
                            { name: 'Canceled', values: [1, 2] },
                        ],
                    }}
                    seriesDescriptions={{ Canceled: 'Runs canceled at this step' }}
                    showLegend
                />
            </div>
        )
        const row = screen.getByText('Canceled').closest('button')!

        fireEvent.mouseEnter(row)
        fireEvent.mouseMove(row)

        expect(await screen.findByText('Runs canceled at this step', {}, { timeout: 3000 })).toBeInTheDocument()
    })
})
