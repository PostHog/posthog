import type { ComponentType } from 'react'

import { lazyWithRetry } from 'lib/utils/retryImport'

import { type ChartSkeleton, type ChartType, shapeOf, vizSpecOf } from './chartTypeDefinition'
import { AreaLoading } from './skeletons/AreaLoading'
import { BarListLoading } from './skeletons/BarListLoading'
import { BarLoading } from './skeletons/BarLoading'
import { LineLoading } from './skeletons/LineLoading'
import { PieLoading } from './skeletons/PieLoading'
import type { VizDefinition, VizProps } from './vizTypes'

const SKELETONS: Record<ChartSkeleton, ComponentType<{ options: unknown }>> = {
    line: LineLoading,
    area: AreaLoading,
    bars: BarLoading,
    pie: PieLoading,
    rows: BarListLoading,
}

/** A chart type as the chart panel draws it: its data read through its shape, and its component loaded on first draw. */
export function vizDefinitionOf(type: ChartType): VizDefinition {
    const View = lazyWithRetry(() => type.load().then((Component) => ({ default: Component })))
    function ShapedChart({ frames, options, onItemClick }: VizProps<unknown>): JSX.Element | null {
        const data = shapeOf(type, options).from(frames)
        return data === null ? null : (
            <View data={data} options={options} variant={type.variant} onItemClick={onItemClick} />
        )
    }
    return {
        ...vizSpecOf(type),
        Component: ShapedChart,
        Loading: SKELETONS[type.skeleton],
        isEmpty: (frames, options) => shapeOf(type, options).from(frames) === null,
    }
}
