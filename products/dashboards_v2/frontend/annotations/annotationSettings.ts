import { z } from 'zod'

export const annotationSettingsSchema = z.strictObject({
    show: z.boolean().optional(),
    /** `all`, or left out, shows every scope; a chart saves `all` to undo a dashboard's narrower scope. */
    scope: z.enum(['all', 'project', 'organization']).optional(),
    style: z.enum(['markers', 'lines', 'hover']).optional(),
})

export type AnnotationSettings = z.infer<typeof annotationSettingsSchema>
export type AnnotationScope = Exclude<NonNullable<AnnotationSettings['scope']>, 'all'>
export type AnnotationStyle = NonNullable<AnnotationSettings['style']>

export type ChartAnnotation = {
    id: string | number
    date: string
    content: string
    scope: AnnotationScope
    emoji?: string | null
    system?: boolean
    author?: { name: string; email?: string; label: string }
    createdAt?: string
    editable?: boolean
}

/** A null removes a setting, so it goes back to what it follows. */
export type AnnotationSettingsChange = { [Key in keyof AnnotationSettings]?: AnnotationSettings[Key] | null }

export function changeAnnotationSettings(
    current: AnnotationSettings | undefined,
    change: AnnotationSettingsChange
): AnnotationSettings | undefined {
    const next: AnnotationSettings = { ...current }
    for (const key of Object.keys(change) as (keyof AnnotationSettings)[]) {
        const value = change[key]
        if (value === null) {
            delete next[key]
        } else if (value !== undefined) {
            Object.assign(next, { [key]: value })
        }
    }
    return Object.keys(next).length > 0 ? next : undefined
}

export function mergeAnnotationSettings(
    board: AnnotationSettings | undefined,
    own: AnnotationSettings | undefined
): AnnotationSettings {
    return { ...board, ...own }
}
