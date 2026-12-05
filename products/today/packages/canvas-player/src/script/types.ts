import type { NumberFormat } from '../types'

/** One spoken line. Without a duration, one is estimated from the word count. */
export interface ScriptLine {
    text: string
    durationMs?: number
    /** Key of the recording for this line, when voice-over exists. The host resolves it to a URL. */
    audio?: string
}

export interface ScriptHeadline {
    label: string
    value: number
    format: NumberFormat
    caption: string
}

export interface SeriesChart {
    kind: 'series'
    unit?: string
    points: { label: string; value: number }[]
    highlight?: { index: number; label: string }
}

export interface SharesChart {
    kind: 'shares'
    items: { label: string; share: number }[]
}

export interface AmbientChart {
    kind: 'ambient'
    intensity: number
}

export type ScriptChart = SeriesChart | SharesChart | AmbientChart

export type SceneType =
    | 'ridge'
    | 'river'
    | 'flags'
    | 'dunes'
    | 'storm'
    | 'tide'
    | 'fireflies'
    | 'aurora'
    | 'constellation'

export interface ScriptScene {
    /** Chooses the landscape and therefore how the chart data becomes shapes. */
    type: SceneType
    product?: string
    headline: ScriptHeadline
    /** Spoken while travelling towards this scene, so it is right whichever scene came before. */
    leadIn?: ScriptLine
    narration: ScriptLine[]
    chart: ScriptChart
}

export interface Script {
    version: number
    year: number
    intro: ScriptLine
    outro: ScriptLine & {
        leadIn?: ScriptLine
        card?: { title: string; value: string; caption: string }
    }
    scenes: ScriptScene[]
}
