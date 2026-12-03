import type { Series } from '@posthog/quill-charts'

import type { ChartProps } from '../../chartTypeDefinition'
import type { TimeSeriesShape } from '../../shapes/timeSeriesShape'
import { TimeSeriesView, type TimeSeriesOptions } from '../timeSeries/TimeSeriesView'
import { HorizontalBars } from './HorizontalBars'

export function BarView({ data, options }: ChartProps<TimeSeriesShape | Series[], TimeSeriesOptions>): JSX.Element {
    return Array.isArray(data) ? (
        <HorizontalBars categories={data} />
    ) : (
        <TimeSeriesView data={data} options={options} variant="bar" />
    )
}
