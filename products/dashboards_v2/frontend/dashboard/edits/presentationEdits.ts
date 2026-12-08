import { type AnnotationSettingsChange, changeAnnotationSettings } from '../../annotations/annotationSettings'
import { type ColorThemeId, type ContentPanelParts, type TileAppearance } from '../../panels/core/panelSchema'
import { fitDescription } from '../document/dashboardSchema'
import { type Dashboard, type Tile, isSectionPanel } from '../document/dashboardTypes'
import { changeTilesWhere } from '../document/tileTree'

/**
 * Presentational edits: they change how a tile looks, such as which of its parts show, and never where a tile sits or
 * what it contains. Layout edits live in `dashboardEdits.ts`. `applyEdit` sends these here and settles the layout after.
 */
export type PresentationEdit =
    | { edit: 'setTilesParts'; ids: string[]; parts: ContentPanelParts }
    | { edit: 'setTilesAppearance'; ids: string[]; appearance: AppearanceChange }
    /** Null goes back to the host's default theme. */
    | { edit: 'setColorTheme'; themeId: ColorThemeId | null }
    | { edit: 'setAnnotations'; annotations: AnnotationSettingsChange }
    | { edit: 'setHoverTooltips'; tooltips: 'single' | 'all' }
    /** A blank title is ignored, so a dashboard always has a name. */
    | { edit: 'setTitle'; title: string }
    | { edit: 'setDescription'; description: string }

/** A null removes the setting, so the tile goes back to its default. */
export type AppearanceChange = { [Key in keyof TileAppearance]?: TileAppearance[Key] | null }

function withChanges<T extends object>(current: T | undefined, change: { [Key in keyof T]?: T[Key] | null }): T {
    const next: Record<string, unknown> = { ...current }
    for (const [key, value] of Object.entries(change)) {
        if (value === null) {
            delete next[key]
        } else if (value !== undefined) {
            next[key] = value
        }
    }
    return next as T
}

function changeParts({ panel, ...tile }: Tile, parts: ContentPanelParts): Tile {
    if (isSectionPanel(panel)) {
        return { ...tile, panel }
    }
    return { ...tile, panel: { ...panel, parts: { ...panel.parts, ...parts } } }
}

function changeAppearance({ panel, ...tile }: Tile, change: AppearanceChange): Tile {
    return { ...tile, panel: { ...panel, appearance: withChanges(panel.appearance, change) } }
}

const picked =
    (ids: string[]) =>
    (tile: Tile): boolean =>
        ids.includes(tile.id)

export function applyPresentationEdit(dashboard: Dashboard, edit: PresentationEdit): Dashboard {
    switch (edit.edit) {
        case 'setTilesParts':
            return changeTilesWhere(dashboard, picked(edit.ids), (tile) => changeParts(tile, edit.parts))
        case 'setTilesAppearance':
            return changeTilesWhere(dashboard, picked(edit.ids), (tile) => changeAppearance(tile, edit.appearance))
        case 'setColorTheme':
            return withChanges(dashboard, { colorTheme: edit.themeId })
        case 'setAnnotations': {
            const annotations = changeAnnotationSettings(dashboard.annotations, edit.annotations)
            return withChanges(dashboard, { annotations: annotations ?? null })
        }
        case 'setHoverTooltips':
            return withChanges(dashboard, { hoverTooltips: edit.tooltips === 'single' ? null : edit.tooltips })
        case 'setTitle': {
            const title = edit.title.trim()
            return title ? { ...dashboard, title } : dashboard
        }
        case 'setDescription':
            return withChanges(dashboard, { description: fitDescription(edit.description.trim()).description ?? null })
    }
}
