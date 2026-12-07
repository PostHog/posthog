import { z } from 'zod'

// pinned: option names. They are saved in dashboards and follow the names quill-charts gives the same settings.

const LEGEND = { group: 'Legend' }
// Fine-tuning that a page offers only when its host asks for it.
const AXES = { group: 'Axes', advanced: true }
const LINES = { group: 'Lines', advanced: true }
const BARS = { group: 'Bars', advanced: true }
const HOVER = { group: 'Hover', advanced: true }

export const valueLabelOptions = {
    valueLabels: z.boolean().optional().meta({ title: 'Show values on series', default: false }),
}

export const legendOptions = {
    legend: z
        .strictObject({
            show: z.boolean().optional().meta({ title: 'Show legend', default: true }),
            position: z
                .enum(['bottom', 'top', 'left', 'right'])
                .optional()
                .meta({ title: 'Position', default: 'bottom' }),
        })
        .optional()
        .meta(LEGEND),
}

const xAxis = z
    .strictObject({
        label: z.string().max(100).optional().meta({ title: 'X-axis label' }),
        tickLabelRotation: z.number().min(-90).max(90).optional().meta({ title: 'X-axis label angle', default: 0 }),
        hide: z.boolean().optional().meta({ title: 'Hide x-axis', default: false }),
    })
    .optional()
    .meta(AXES)

const yAxisLabel = z.string().max(100).optional().meta({ title: 'Y-axis label' })
const yAxisScale = z
    .enum(['linear', 'log'])
    .optional()
    .meta({ title: 'Y-axis scale', default: 'linear', labels: { log: 'Logarithmic' }, advanced: false })
const yAxisHide = z.boolean().optional().meta({ title: 'Hide y-axis', default: false })

const gridOptions = {
    showGrid: z
        .boolean()
        .optional()
        .meta({ title: 'Grid lines', default: true, ...AXES }),
    showAxisLines: z
        .boolean()
        .optional()
        .meta({ title: 'Axis lines', default: true, ...AXES }),
    showTickMarks: z
        .boolean()
        .optional()
        .meta({ title: 'Tick marks', default: true, ...AXES }),
}

export const lineAxisOptions = {
    xAxis,
    yAxis: z
        .strictObject({
            label: yAxisLabel,
            scale: yAxisScale,
            startAtZero: z.boolean().optional().meta({ title: 'Start y-axis at zero', default: true }),
            min: z.number().optional().meta({ title: 'Y-axis minimum' }),
            max: z.number().optional().meta({ title: 'Y-axis maximum' }),
            hide: yAxisHide,
        })
        .optional()
        .meta(AXES),
    ...gridOptions,
}

/** A bar's length is its value, so its axis always starts at zero and takes no range. */
export const barAxisOptions = {
    xAxis,
    yAxis: z.strictObject({ label: yAxisLabel, scale: yAxisScale, hide: yAxisHide }).optional().meta(AXES),
    ...gridOptions,
}

export const lineStyleOptions = {
    curve: z
        .enum(['monotone', 'linear'])
        .optional()
        .meta({
            title: 'Line shape',
            default: 'monotone',
            labels: { monotone: 'Smooth', linear: 'Straight' },
            ...LINES,
        }),
    stroke: z
        .strictObject({ width: z.number().min(0).max(10).optional().meta({ title: 'Line width', default: 2 }) })
        .optional()
        .meta(LINES),
    points: z
        .strictObject({ radius: z.number().min(0).max(10).optional().meta({ title: 'Point size' }) })
        .optional()
        .meta(LINES),
}

export const areaFillOptions = {
    fill: z
        .strictObject({
            opacity: z.number().min(0).max(1).optional().meta({ title: 'Fill opacity', default: 0.5 }),
            gradient: z.boolean().optional().meta({ title: 'Fade fill to the baseline', default: false }),
        })
        .optional()
        .meta(LINES),
}

export const barCornerOptions = {
    barCornerRadius: z
        .number()
        .min(0)
        .max(20)
        .optional()
        .meta({ title: 'Corner radius', default: 4, ...BARS }),
}

export const barStyleOptions = {
    ...barCornerOptions,
    fillStyle: z
        .enum(['flat', 'gradient', 'gloss'])
        .optional()
        .meta({ title: 'Bar fill', default: 'flat', ...BARS }),
    bandPadding: z
        .number()
        .min(0)
        .max(0.9)
        .optional()
        .meta({ title: 'Bar spacing', default: 0.2, ...BARS }),
}

export const hoverOptions = {
    showCrosshair: z
        .boolean()
        .optional()
        .meta({ title: 'Show line at cursor', default: true, ...HOVER }),
    tooltip: z
        .strictObject({
            showTotal: z.boolean().optional().meta({ title: 'Show total in tooltip', default: false }),
            hideZeroRows: z.boolean().optional().meta({ title: 'Hide zero values in tooltip', default: false }),
        })
        .optional()
        .meta(HOVER),
}

const timeSeriesOptionsSchema = z.strictObject({
    ...valueLabelOptions,
    ...legendOptions,
    ...lineAxisOptions,
    ...hoverOptions,
})

export type TimeSeriesOptions = z.infer<typeof timeSeriesOptionsSchema>

const seriesStyleSchema = z.strictObject({ ...lineStyleOptions, ...areaFillOptions })

export type SeriesStyleOptions = Pick<z.infer<typeof seriesStyleSchema>, 'stroke' | 'points' | 'fill'>
