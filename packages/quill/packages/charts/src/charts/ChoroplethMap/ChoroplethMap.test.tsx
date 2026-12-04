import { fireEvent, waitFor } from '@testing-library/react'

import type { ChartTheme } from '../../core/types'
import { getChartTooltip, renderChart } from '../../testing'
import { computeMapLayout } from './choropleth-layout'
import { ChoroplethMap } from './ChoroplethMap'
import { loadGeography } from './geography'
import type { ChoroplethDatum } from './types'

const THEME: ChartTheme = { colors: ['#1f77b4'], backgroundColor: '#ffffff', axisColor: '#444444' }
const DATA: ChoroplethDatum[] = [
    { id: 'BR', value: 300 },
    { id: 'US', value: 700 },
]

// Mirrors the chart's own layout in the mocked 800x400 wrapper with its 4px margins.
async function centerOf(id: string): Promise<{ clientX: number; clientY: number }> {
    const geography = await loadGeography('countries')
    const layout = computeMapLayout(geography, { left: 4, top: 4, width: 792, height: 392 })
    const [x0, y0, x1, y1] = layout.areas[geography.areas.findIndex((area) => area.id === id)].bounds
    return { clientX: (x0 + x1) / 2, clientY: (y0 + y1) / 2 }
}

describe('ChoroplethMap', () => {
    it('shows the hovered country in the tooltip and reports it on click', async () => {
        const onAreaClick = jest.fn()
        const { chart } = renderChart(
            <ChoroplethMap geography="countries" data={DATA} theme={THEME} onAreaClick={onAreaClick} />
        )
        await waitFor(() => expect(chart.canvas.getAttribute('aria-label')).toContain('2 of'))
        const brazil = await centerOf('BR')

        await waitFor(() => {
            fireEvent.mouseMove(chart.element, brazil)
            expect(getChartTooltip()?.textContent).toContain('Brazil')
        })
        expect(getChartTooltip()?.textContent).toContain('300(30%)')

        fireEvent.click(chart.element, brazil)
        expect(onAreaClick).toHaveBeenCalledWith(expect.objectContaining({ id: 'BR', name: 'Brazil', value: 300 }))
    })
})
