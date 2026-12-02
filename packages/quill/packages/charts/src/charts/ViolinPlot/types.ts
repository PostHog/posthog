/** The raw observations behind one violin. The chart derives the shape, the median and the mean
 *  from them, so a consumer passes the values, not a summary.
 *
 *  The sorted values are cached against the datum object, so do not change `values` in place:
 *  pass a new datum (or a new array in a new datum) when the observations change. */
export interface ViolinPlotDatum {
    /** Every observation in this group. Non-finite values are ignored. */
    values: number[]
}

/** Series shape for the ViolinPlot chart. Unlike the generic `Series` (whose `data` is
 *  `number[]`), each entry holds the observations behind one violin. `data.length` must match
 *  the chart's `labels.length`; entries may be `null` for missing x positions. */
export interface ViolinPlotSeries<Meta = unknown> {
    /** Unique identifier — used for React keys, scale group keys, and tooltip joins. */
    key: string
    /** Human-readable label used in legends/tooltips. */
    label: string
    /** Optional CSS color. When omitted (or empty), the chart picks one from `theme.colors`. */
    color?: string
    /** One set of observations per x label, or `null` for missing data at that index. */
    data: (ViolinPlotDatum | null)[]
    /** Free-form metadata flowed through to tooltip handlers. */
    meta?: Meta
    /** Visibility controls. Mirrors `Series.visibility` but with only the flags ViolinPlot honors. */
    visibility?: {
        excluded?: boolean
        tooltip?: boolean
    }
}

/** Summary statistics of one violin's observations, shown in the tooltip. */
export interface ViolinSummary {
    count: number
    min: number
    p25: number
    median: number
    mean: number
    p75: number
    max: number
}

export interface ViolinShape {
    /** Ascending by value. `width` is the density as a share of the violin's widest point. */
    outline: { value: number; width: number }[]
    median: number
    mean: number
    markers: number[]
}
