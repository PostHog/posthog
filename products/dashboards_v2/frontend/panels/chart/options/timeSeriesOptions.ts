import { z } from 'zod'

// pinned: option names. They are saved in dashboards and follow the names quill-charts gives the same settings.

const LEGEND = 'Legend'
const AXES = 'Axes'
const LINES = 'Lines'
const BARS = 'Bars'
const HOVER = 'Hover'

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
        .meta({ group: LEGEND }),
}

const xAxis = z
    .strictObject({
        label: z.string().max(100).optional().meta({ title: 'X-axis label' }),
        tickLabelRotation: z.number().min(-90).max(90).optional().meta({ title: 'X-axis label angle', default: 0 }),
        hide: z.boolean().optional().meta({ title: 'Hide x-axis', default: false }),
    })
    .optional()
    .meta({ group: AXES })

const yAxisLabel = z.string().max(100).optional().meta({ title: 'Y-axis label' })
const yAxisScale = z
    .enum(['linear', 'log'])
    .optional()
    .meta({ title: 'Y-axis scale', default: 'linear', labels: { log: 'Logarithmic' } })
const yAxisHide = z.boolean().optional().meta({ title: 'Hide y-axis', default: false })

const gridOptions = {
    showGrid: z.boolean().optional().meta({ title: 'Grid lines', group: AXES, default: true }),
    showAxisLines: z.boolean().optional().meta({ title: 'Axis lines', group: AXES, default: true }),
    showTickMarks: z.boolean().optional().meta({ title: 'Tick marks', group: AXES, default: true }),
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
        .meta({ group: AXES }),
    ...gridOptions,
}

/** A bar's length is its value, so its axis always starts at zero and takes no range. */
export const barAxisOptions = {
    xAxis,
    yAxis: z.strictObject({ label: yAxisLabel, scale: yAxisScale, hide: yAxisHide }).optional().meta({ group: AXES }),
    ...gridOptions,
}

export const lineStyleOptions = {
    curve: z
        .enum(['monotone', 'linear'])
        .optional()
        .meta({
            title: 'Line shape',
            group: LINES,
            default: 'monotone',
            labels: { monotone: 'Smooth', linear: 'Straight' },
        }),
    stroke: z
        .strictObject({ width: z.number().min(0).max(10).optional().meta({ title: 'Line width', default: 2 }) })
        .optional()
        .meta({ group: LINES }),
    points: z
        .strictObject({ radius: z.number().min(0).max(10).optional().meta({ title: 'Point size' }) })
        .optional()
        .meta({ group: LINES }),
}

export const lineGapOptions = {
    connectNulls: z.boolean().optional().meta({ title: 'Join lines across gaps', group: LINES }),
}

export const areaFillOptions = {
    fill: z
        .strictObject({
            opacity: z.number().min(0).max(1).optional().meta({ title: 'Fill opacity', default: 0.5 }),
            gradient: z.boolean().optional().meta({ title: 'Fade fill to the baseline', default: false }),
        })
        .optional()
        .meta({ group: LINES }),
}

export const barCornerOptions = {
    barCornerRadius: z.number().min(0).max(20).optional().meta({ title: 'Corner radius', group: BARS, default: 4 }),
}

export const barStyleOptions = {
    ...barCornerOptions,
    fillStyle: z
        .enum(['flat', 'gradient', 'gloss'])
        .optional()
        .meta({ title: 'Bar fill', group: BARS, default: 'flat' }),
    bandPadding: z.number().min(0).max(0.9).optional().meta({ title: 'Bar spacing', group: BARS, default: 0.2 }),
}

export const hoverOptions = {
    showCrosshair: z.boolean().optional().meta({ title: 'Show line at cursor', group: HOVER, default: true }),
    tooltip: z
        .strictObject({
            showTotal: z.boolean().optional().meta({ title: 'Show total in tooltip', default: false }),
            hideZeroRows: z.boolean().optional().meta({ title: 'Hide zero values in tooltip', default: false }),
        })
        .optional()
        .meta({ group: HOVER }),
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
