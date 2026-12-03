import type { DataFrame } from '../../query/queryTypes'

const MAX_SUGGESTED = 4

const SUGGESTED_BY_SHAPE = {
    time: ['line', 'bar', 'area', 'metric'],
    categories: ['bar-list', 'pie', 'table', 'proportion'],
    number: ['big-number', 'metric', 'gauge', 'table'],
}

type Shape = keyof typeof SUGGESTED_BY_SHAPE

function shapeOf(frames: DataFrame[]): Shape {
    const fields = frames.flatMap((frame) => frame.fields).filter((field) => field.values.length > 0)
    if (fields.some((field) => field.type === 'time')) {
        return 'time'
    }
    return fields.some((field) => field.type === 'string') ? 'categories' : 'number'
}

/**
 * Up to four kinds of chart that suit the shape of `frames`, always with `current` among them. Without frames, the
 * ones for data over time, the shape of the sample data.
 */
export function suggestedVizTypes(frames: DataFrame[] | undefined, current: string, available: string[]): string[] {
    const suggested = SUGGESTED_BY_SHAPE[frames ? shapeOf(frames) : 'time'].filter((type) => available.includes(type))
    if (!suggested.includes(current) && available.includes(current)) {
        suggested.splice(MAX_SUGGESTED - 1, Infinity, current)
    }
    return suggested.slice(0, MAX_SUGGESTED)
}
