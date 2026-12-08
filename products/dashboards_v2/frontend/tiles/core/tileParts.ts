import type { PanelSlots } from '../../panels/core/panelDefinition'
import { type SavedPanel, type ContentPanelParts } from '../../panels/core/panelSchema'

/**
 * Whether a content tile has anything to put in a part. The header has the title and the panel type's header actions.
 * The footer needs something from the panel type.
 */
export function hasPart(panel: SavedPanel, part: keyof ContentPanelParts, slots: PanelSlots): boolean {
    switch (part) {
        case 'header':
            return !!panel.title || slots.hasHeader
        case 'footer':
            return slots.hasFooter
    }
}

export function showsPart(panel: SavedPanel, part: keyof ContentPanelParts): boolean {
    return panel.parts?.[part] !== false
}

export function isPartShown(panel: SavedPanel, part: keyof ContentPanelParts, slots: PanelSlots): boolean {
    return hasPart(panel, part, slots) && showsPart(panel, part)
}

/** Marks a tile that is not mounted yet. Its menu and an image capture tell it apart from a tile that is loading. */
export const TILE_PLACEHOLDER_CLASS = 'DashboardTileGrid__placeholder'
export const INTERACTIVE_ONLY_CLASS = 'dash-ContentTile--interactive-only'
export const DESCRIPTION_ICON_CLASS = 'dash-DescriptionIcon'
/** On a description's text that only an image or a printed page shows, because neither has a hover to open the icon. */
export const DESCRIPTION_IMAGE_ONLY_CLASS = 'dash-DescriptionIcon__image-text'
