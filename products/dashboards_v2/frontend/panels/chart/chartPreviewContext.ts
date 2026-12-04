import { createContext } from 'react'

/** True inside a small, still picture of a chart. A chart leaves out what crowds it at that size, such as its legend. */
export const ChartPreviewContext = createContext(false)
