/** A `{name}` placeholder that the scene embedding the editor fills in when it runs the query for real. */
export interface SQLEditorPlaceholder {
    name: string
    description: string
    /** Stands in for the real value whenever the editor runs or checks the query, with the same type. */
    previewValue: SQLEditorPlaceholderValue
}

export type SQLEditorPlaceholderValue = string | number | boolean

export function placeholderPreviewValues(
    placeholders: SQLEditorPlaceholder[]
): Record<string, SQLEditorPlaceholderValue> | null {
    if (placeholders.length === 0) {
        return null
    }
    return Object.fromEntries(placeholders.map((placeholder) => [placeholder.name, placeholder.previewValue]))
}
