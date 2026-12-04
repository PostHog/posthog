import { createContext, useContext } from 'react'

import type { DataFrame } from '../../query/queryTypes'
import { previewFrames } from './data/previewFrames'

/** True inside a small, still picture of a chart. A chart leaves out what crowds it at that size, such as its legend. */
export const ChartPreviewContext = createContext(false)

/** The frames to draw one mark per point from. Inside a preview they are thinned, so a set of small charts stays cheap. */
export function usePreviewFrames(frames: DataFrame[]): DataFrame[] {
    return useContext(ChartPreviewContext) ? previewFrames(frames) : frames
}
