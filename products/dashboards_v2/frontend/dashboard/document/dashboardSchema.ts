import { z } from 'zod'

import { AccessControlLevel } from '~/types'

import { annotationSettingsSchema } from '../../annotations/annotationSettings'
import { ACCENT_COLOR_KEYS, HEX_COLOR } from '../../panels/core/accentColors'
import {
    colorThemeIdSchema,
    contentPanelPartsSchema,
    contentPanelSchema,
    sharedPanelSchema,
    tileAppearanceSchema,
} from '../../panels/core/panelSchema'

/**
 * The dashboard document as JSON. These schemas, with the panel, time range and query schemas they import, are the only
 * definition of its shape: the types in `dashboardTypes.ts` are inferred from them, and `validateDashboard` checks
 * documents against them. Objects accept fields they don't know, as the boards API does, so a board a newer client saved
 * still opens. Parsing strips those fields, so load the document as given once it is valid, and the fields survive the
 * next save. `validateDashboard` reports them as warnings, so a misspelled field in a hand-written dashboard still shows.
 */

/**
 * The most rows a content tile, or the height a person gives a section, can have, so one tile in a hostile document
 * cannot stretch the page without end. A section's own height is not capped, because it is worked out from its tiles.
 * `validateDashboard` reports a taller one. The schemas accept it, so a board saved with one still loads.
 */
export const MAX_TILE_ROWS = 50

/** The boards API refuses a longer description (`MAX_BOARD_DESCRIPTION_LENGTH` in `products/board_specs`). */
export const MAX_DASHBOARD_DESCRIPTION_LENGTH = 400

/**
 * A description cut to the limit, for a document from outside or saved before the limit. It counts characters as the
 * API does, so an emoji at the cut is kept whole.
 */
export function fitDescription(description: unknown): { description?: string } {
    if (!description) {
        return {}
    }
    return { description: Array.from(String(description)).slice(0, MAX_DASHBOARD_DESCRIPTION_LENGTH).join('') }
}

export const tilePlaceSchema = z.object({
    x: z.int().nonnegative(),
    y: z.int().nonnegative(),
    w: z.int().positive(),
    h: z.int().positive(),
})

/** A tile's panel in a saved document when the panel is shared: its key in `panels`, and how this tile shows it. */
export const panelRefSchema = z.object({
    ref: z.string().min(1),
    parts: contentPanelPartsSchema.optional(),
    appearance: tileAppearanceSchema.optional(),
})

/**
 * A grid inside a tile. Its cells line up with the cells of the grid it sits in: one row for the header, then its
 * own tiles. Its height always fits its tiles, so `place.h` of a section tile is worked out, never chosen.
 */
export const sectionPanelSchema = z.object({
    type: z.literal('section'),
    title: z.string(),
    /** Shown where `appearance.description` says, which is an icon next to the title when missing. */
    description: z.string().optional(),
    collapsed: z.boolean().optional(),
    appearance: tileAppearanceSchema.optional(),
    /** The height a person resized the section to, in rows. It still grows past this when its tiles need more. */
    minRows: z.int().positive().optional(),
    get tiles(): z.ZodArray<typeof tileSchema> {
        return z.array(tileSchema)
    },
})

export const tileSchema = z.object({
    id: z.string().min(1),
    place: tilePlaceSchema,
    get panel(): z.ZodUnion<[typeof sectionPanelSchema, typeof contentPanelSchema]> {
        return z.union([sectionPanelSchema, contentPanelSchema])
    },
})

const tabColorSchema = z.union([z.enum(ACCENT_COLOR_KEYS), z.string().regex(HEX_COLOR)]).optional()

export const gridTabSchema = z.object({
    id: z.string().min(1),
    title: z.string(),
    color: tabColorSchema,
    tiles: z.array(tileSchema),
})

/** A tab that goes somewhere else when picked, such as another dashboard or another page, and holds no tiles. */
export const linkTabSchema = z.object({
    id: z.string().min(1),
    title: z.string(),
    color: tabColorSchema,
    /**
     * A path in PostHog, such as `/dashboard-v2?tab=errors`, or an http(s) URL. Anything else could run script. The
     * browser drops tabs and newlines before it reads a URL, so `/\t/host` would leave the site.
     */
    href: z
        .string()
        .refine(
            (href) => /^(\/(?![/\\])|https?:\/\/)/i.test(href.replace(/[\t\n\r]/g, '')),
            'A link tab goes to a PostHog path or an http(s) URL'
        ),
})

export const dashboardTabSchema = z.union([gridTabSchema, linkTabSchema])

/**
 * A filter a person added to the dashboard. `type` names a kind of filter the host supplies, and `config` is that
 * kind's own settings, such as which property it filters on. Each viewer picks their own value, unless the filter is
 * locked: then everyone who can't edit the dashboard gets `value`.
 */
export const dashboardFilterSchema = z.object({
    id: z.string().min(1),
    type: z.string().min(1),
    label: z.string().optional(),
    config: z.unknown(),
    locked: z.boolean().optional(),
    /**
     * Where the filter's control shows: `bar` gives it its own pill in the row of filters under the title, `menu` folds
     * it into a dropdown. Left out, variables go on the bar and other filters in the menu.
     */
    placement: z.enum(['bar', 'menu']).optional(),
    value: z.unknown().optional(),
})

export const ONE_GRID_TAB = 'A dashboard needs at least one tab with tiles'

export const DASHBOARD_SCHEMA_VERSION = 2 as const

export const dashboardSchema = z.object({
    version: z.literal(DASHBOARD_SCHEMA_VERSION, {
        error: (issue) =>
            typeof issue.input === 'number' && issue.input > DASHBOARD_SCHEMA_VERSION
                ? 'This dashboard was saved by a newer version of PostHog. Refresh the page to open it.'
                : `A dashboards v2 document has version ${DASHBOARD_SCHEMA_VERSION}`,
    }),
    title: z.string(),
    description: z.string().optional(),
    /** Copied out of the document by the boards API, so a list of boards can show and filter them. */
    tags: z.array(z.string()).optional(),
    folder: z.string().optional(),
    /** The viewer's access to this dashboard, as v1 dashboards carry it. Missing means the project-wide level. */
    user_access_level: z.enum(AccessControlLevel).optional(),
    /**
     * Whether viewers see the filter bar to pick a time range and filter values. Hiding it locks the view without
     * deleting the filters: the saved default time range still applies, and the other filters wait unapplied.
     */
    /** Missing shows the bar. */
    showFilterBar: z.boolean().optional(),
    filters: z.array(dashboardFilterSchema).optional(),
    /** The saved color theme every chart draws with, unless its tile or section picks its own. */
    colorTheme: colorThemeIdSchema.optional(),
    annotations: annotationSettingsSchema.optional(),
    /** Whether hovering a time-series chart shows its tooltip only, or every chart's tooltip at that time.
     *  An unknown value from a newer client reads as the default rather than failing the whole board. */
    hoverTooltips: z.enum(['single', 'all']).optional().catch(undefined),
    tabs: z.array(dashboardTabSchema).refine((tabs) => tabs.some((tab) => 'tiles' in tab), ONE_GRID_TAB),
})

/** A tile's own panel in a saved document. A shared panel is saved once in `panels`, so its tiles carry no `ref` here. */
export const documentContentPanelSchema = contentPanelSchema.omit({ ref: true })

const documentSectionSchema = sectionPanelSchema.extend({
    get tiles(): z.ZodArray<typeof documentTileSchema> {
        return z.array(documentTileSchema)
    },
})

const documentTileSchema = tileSchema.extend({
    get panel(): z.ZodUnion<[typeof documentSectionSchema, typeof documentContentPanelSchema, typeof panelRefSchema]> {
        return z.union([documentSectionSchema, documentContentPanelSchema, panelRefSchema])
    },
})

/**
 * The dashboard as it is saved. It is `dashboardSchema` with shared panels stored once: a tile shows one through a
 * `panelRefSchema`, and `loadDashboard` puts each back on its tiles.
 */
export const dashboardDocumentSchema = dashboardSchema.extend({
    panels: z.record(z.string(), sharedPanelSchema).optional(),
    tabs: z
        .array(z.union([gridTabSchema.extend({ tiles: z.array(documentTileSchema) }), linkTabSchema]))
        .refine((tabs) => tabs.some((tab) => 'tiles' in tab), ONE_GRID_TAB),
})
