import { hideLegend, orientation, stack } from '../../chartOptions'
import { defineChartType } from '../../chartTypeDefinition'
import { categoriesShape } from '../../shapes/categoriesShape'
import { timeSeriesShape } from '../../shapes/timeSeriesShape'
import { TIME_SERIES_SIZE } from '../timeSeries/timeSeriesSize'

export const barChart = defineChartType({
    type: 'bar',
    label: 'Bar chart',
    group: 'Time series',
    size: TIME_SERIES_SIZE,
    shape: (options) => (options.orientation === 'horizontal' ? categoriesShape : timeSeriesShape),
    options: [stack, orientation, hideLegend],
    skeleton: 'bars',
    load: () => import('./BarView').then((module) => module.BarView),
})
