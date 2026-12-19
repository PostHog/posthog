import { z } from 'zod'

import { ACCENT_COLOR_KEYS, ACCENT_COLORS, HEX_COLOR } from './accentColors'

/**
 * A saved theme's number or a built-in theme's name. Any name is accepted, so a board that picked a theme this client
 * does not know still opens, and its charts keep the theme from above.
 */
export const colorThemeIdSchema = z.union([z.int().positive(), z.string().min(1)])
export type ColorThemeId = z.infer<typeof colorThemeIdSchema>

/** Which parts of a content tile show. A part that is missing shows. */
export const contentPanelPartsSchema = z.object({
    header: z.boolean().optional(),
    footer: z.boolean().optional(),
})

export const TILE_DESCRIPTION_MODES = ['icon', 'below', 'hidden'] as const

/** How a tile looks. A setting that is missing is on. */
export const tileAppearanceSchema = z.object({
    border: z.boolean().optional(),
    /** Where a tile shows its description. Missing means `icon`, which an image of the tile shows as `below`. */
    description: z.enum(TILE_DESCRIPTION_MODES).optional(),
    /**
     * What the Background menu saves: an accent color's name or its theme color, a hex code, or `transparent`, which removes the
     * background. Nothing else, because the value goes into a style.
     */
    backgroundColor: z
        .union([
            z.enum(ACCENT_COLOR_KEYS),
            z.enum(ACCENT_COLOR_KEYS.map((key) => ACCENT_COLORS[key].css) as [string, ...string[]]),
            z.string().regex(HEX_COLOR),
            z.literal('transparent'),
        ])
        .optional(),
    /** The saved color theme the tile's charts draw with, over the dashboard's. */
    colorTheme: colorThemeIdSchema.optional(),
})

/**
 * The fields every content tile has. Everything specific to the panel type, such as a chart's query, sits in
 * `config`, which is checked against the type's own `configSchema`.
 */
export const contentPanelSchema = z.object({
    /** Names the panel type that renders it. The host supplies the types, so this is open, except for `section`. */
    type: z.string().refine((type) => type !== 'section', 'A section needs a title and tiles'),
    title: z.string().optional(),
    description: z.string().optional(),
    refreshedAt: z.iso.datetime({ offset: true }).optional(),
    parts: contentPanelPartsSchema.optional(),
    appearance: tileAppearanceSchema.optional(),
    config: z.unknown(),
    /** Set once the panel shows on more than one tile. Its content is then saved once, in the document's `panels`. */
    ref: z.string().min(1).optional(),
})

/** A panel shown on several tiles. Each tile chooses its own parts and appearance. */
export const sharedPanelSchema = contentPanelSchema.omit({ parts: true, appearance: true, ref: true })

export type ContentPanelParts = z.infer<typeof contentPanelPartsSchema>

export type TileAppearance = z.infer<typeof tileAppearanceSchema>

export type TileDescriptionMode = (typeof TILE_DESCRIPTION_MODES)[number]

/** Where a tile or a section shows its description, and the text to show: none when it has no description or hides it. */
export function shownDescription(panel: { description?: string; appearance?: TileAppearance }): {
    mode: TileDescriptionMode
    text: string | undefined
} {
    const mode = panel.appearance?.description ?? 'icon'
    return { mode, text: mode === 'hidden' ? undefined : panel.description || undefined }
}

export type ContentPanel<Config> = Omit<z.infer<typeof contentPanelSchema>, 'config'> & { config: Config }

/** A panel as saved. Its `config` is checked against its type's `configSchema` before the type's own code uses it. */
export type SavedPanel = ContentPanel<z.infer<typeof contentPanelSchema>['config']>
