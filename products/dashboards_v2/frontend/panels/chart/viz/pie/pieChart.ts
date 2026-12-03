import { defineChartType } from '../../chartTypeDefinition'
import { categoriesShape } from '../../shapes/categoriesShape'

export const pieChart = defineChartType({
    type: 'pie',
    label: 'Pie chart',
    group: 'Breakdown',
    size: { w: 8, h: 14, minW: 4, minH: 8 },
    shape: categoriesShape,
    options: [],
    skeleton: 'pie',
    clickable: true,
    load: () => import('./PieView').then((module) => module.PieView),
})
