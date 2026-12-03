import { defineChartType } from '../../chartTypeDefinition'
import { categoriesShape } from '../../shapes/categoriesShape'

export const barListChart = defineChartType({
    type: 'bar-list',
    label: 'Bar list',
    group: 'Breakdown',
    size: { w: 8, h: 14, minW: 4, minH: 6 },
    shape: categoriesShape,
    options: [],
    skeleton: 'rows',
    clickable: true,
    load: () => import('./BarListView').then((module) => module.BarListView),
})
