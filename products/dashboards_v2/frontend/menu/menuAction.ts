import type { ReactNode } from 'react'

type MenuActionBase = {
    /**
     * Stable, so a panel type's `menuActions` or a host's `tileActions`, `tilePlacementActions` and `dashboardActions` can
     * find an action by it. Built in for a content tile: `download`, `copy`, `parts`, `background-color`, plus a chart's
     * `chart-type` and `chart-options`. Built in for a section: `rename`, `download`, `copy`, `auto-layout`, `parts`, `background-color`. Built
     * in for where a tile sits: `slideshow`, `move`, `add-to-tab`, `duplicate`, `remove`, and `duplicate` and `remove` for a section. Built in for the
     * dashboard: `download`, `copy`, `tab-appearance`, `allow-filters`.
     */
    key: string
    label: string
    dataAttr: string
    disabledReason: string | null
    destructive?: boolean
    onSelect?: () => void
    submenu?: MenuAction[]
    /** Set on an action that is a toggle, or on one choice of a `choice` submenu: whether it is on. */
    checked?: boolean
    /** Set on a submenu whose entries are exclusive choices, such as a chart type. They show as radio items. */
    choice?: boolean
    /**
     * Where the action sits in the menu: `dashboard` for where the tile sits, `view` for looking at it or taking it
     * elsewhere, `display` for how it looks, `filters` for the filter bar, and `import` for bringing in another
     * tool's board. Left out, it sits with the other actions, first. A `destructive` action
     * always sits last, on its own.
     */
    group?: MenuGroup
    /** Set on a submenu's entries to split them under headings, such as `Image` and `Data`. One heading alone is not shown. */
    section?: string
    /** Set on every entry of a section whose entries are exclusive choices. They show as radio items, with `checked` on the current one. */
    exclusive?: boolean
    /** Makes a picture of what the tile holds, so a tile's menu disables it while the tile is still loading. */
    needsLoaded?: boolean
    /**
     * The color a choice shows. When every choice of a `choice` submenu has one, they show as a row of swatches in the
     * menu itself. Null shows a crossed-out swatch, for no color.
     */
    swatch?: string | null
    /**
     * Draws what the choice would look like. When every choice of a `choice` submenu has one, they show as a grid of
     * previews in the submenu. Called only while the submenu is open.
     */
    preview?: () => ReactNode
    /**
     * On a submenu of choices with previews: the few to show first under `label`, worked out when the menu opens.
     * Every choice is also in a submenu named after its `section`.
     */
    featured?: { label: string; keys: () => string[] }
    /** Set on a swatch row to end it with a swatch that opens a field for any hex color. */
    customColor?: { value: string | null; onPick: (hex: string) => void }
    /** Picking it leaves the menu open, for a choice someone may want to compare with the next one. */
    keepOpen?: boolean
}

/**
 * `loading` marks an entry that is waiting, not refused, and shows a spinner in place of the reason. It always comes
 * with the `disabledReason` that says what the entry waits for.
 */
export type MenuAction = MenuActionBase & ({ loading?: false } | { loading: true; disabledReason: string })

/** In menu order, after the ungrouped actions. */
export const MENU_GROUPS = [
    { group: 'dashboard', label: 'Tile' },
    { group: 'view', label: 'View & share' },
    { group: 'display', label: 'Display' },
    { group: 'filters', label: 'Filters' },
    { group: 'import', label: 'Import' },
] as const

export type MenuGroup = (typeof MENU_GROUPS)[number]['group']
