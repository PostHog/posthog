import { createContext, useContext } from 'react'

import type { AnnotationSettings, ChartAnnotation } from './annotationSettings'

export type AnnotationActions = {
    onAdd?: (date: string) => void
    onEdit?: (annotation: ChartAnnotation) => void
    onDelete?: (annotation: ChartAnnotation) => void
}

export type ChartAnnotations = AnnotationActions & {
    annotations: ChartAnnotation[]
    settings: AnnotationSettings
    /** The project the annotations belong to. A chart that reads another project shows none. */
    projectId?: number
}

export const AnnotationsContext = createContext<ChartAnnotations | null>(null)

export function useAnnotationsContext(): ChartAnnotations | null {
    return useContext(AnnotationsContext)
}
