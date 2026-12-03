import { PieChart, type Series } from '@posthog/quill-charts'

import { clickFromSeries } from '../../chartClick'
import type { ChartProps } from '../../chartTypeDefinition'

export function PieView({ data, onItemClick }: ChartProps<Series[], unknown>): JSX.Element {
    return (
        <PieChart
            series={data}
            onSliceClick={onItemClick && (({ series, value }) => onItemClick(clickFromSeries(series, value)))}
        />
    )
}
