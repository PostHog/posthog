import { hideLegend } from '../../chartOptions'
import { defineChartType } from '../../chartTypeDefinition'
import { timeSeriesShape } from '../../shapes/timeSeriesShape'
import { TIME_SERIES_SIZE } from '../timeSeries/timeSeriesSize'

export const lineChart = defineChartType({
    type: 'line',
    label: 'Line chart',
    group: 'Time series',
    size: TIME_SERIES_SIZE,
    shape: timeSeriesShape,
    options: [hideLegend],
    skeleton: 'line',
    load: () => import('../timeSeries/TimeSeriesView').then((module) => module.TimeSeriesView),
})
