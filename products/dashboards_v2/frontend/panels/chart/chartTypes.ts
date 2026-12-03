import type { ChartType } from './chartTypeDefinition'
import { areaChart } from './viz/area/areaChart'
import { barChart } from './viz/bar/barChart'
import { barListChart } from './viz/barList/barListChart'
import { lineChart } from './viz/line/lineChart'
import { pieChart } from './viz/pie/pieChart'

/** The chart types built on shapes and shared options, in add menu order. */
export const CHART_TYPES: ChartType[] = [lineChart, barChart, areaChart, pieChart, barListChart]
