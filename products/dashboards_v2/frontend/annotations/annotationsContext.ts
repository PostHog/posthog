import { createContext } from 'react'

import type { AnnotationSettings, ChartAnnotation } from './annotationSettings'

export type AnnotationActions = {
    onAdd?: (date: string) => void
    onEdit?: (annotation: ChartAnnotation) => void
    onDelete?: (annotation: ChartAnnotation) => void
}

export type ChartAnnotations = AnnotationActions & {
    annotations: ChartAnnotation[]
    settings: AnnotationSettings
}

export const AnnotationsContext = createContext<ChartAnnotations | null>(null)
