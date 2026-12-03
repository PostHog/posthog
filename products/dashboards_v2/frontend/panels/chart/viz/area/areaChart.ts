import { hideLegend } from '../../chartOptions'
import { defineChartType } from '../../chartTypeDefinition'
import { timeSeriesShape } from '../../shapes/timeSeriesShape'
import { TIME_SERIES_SIZE } from '../timeSeries/timeSeriesSize'

export const areaChart = defineChartType({
    type: 'area',
    label: 'Area chart',
    group: 'Time series',
    size: TIME_SERIES_SIZE,
    shape: timeSeriesShape,
    options: [hideLegend],
    skeleton: 'area',
    variant: 'area',
    load: () => import('../timeSeries/TimeSeriesView').then((module) => module.TimeSeriesView),
})
