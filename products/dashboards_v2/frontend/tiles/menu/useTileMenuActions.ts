import posthog from 'posthog-js'

// TODO(2026-11-27): Replace with quill once it can; the app does not mount quill's ToastProvider yet.
// oxlint-disable-next-line no-restricted-imports
import { lemonToast } from 'lib/lemon-ui/LemonToast'

import { exportActions } from '../../dashboard/actions/dashboardImage'
import { jsonEntries, tileDocument } from '../../dashboard/actions/dashboardJson'
import { useDashboard } from '../../dashboard/core/dashboardContext'
import {
    type SectionPanel,
    type Tile,
    gridTabs,
    isSectionPanel,
    panelRef,
} from '../../dashboard/document/dashboardTypes'
import { everyTile } from '../../dashboard/document/tileTree'
import type { DashboardEdit } from '../../dashboard/edits/dashboardEdits'
import type { MenuAction } from '../../menu/menuAction'
import { useAppearance } from '../../panels/core/appearance'
import { type SavedPanel } from '../../panels/core/panelSchema'
import { findPanel } from '../../panels/core/panelSpec'
import { backgroundColorAction, colorThemeAction, showAction } from './appearanceActions'

/**
 * What a content tile does to itself: its image, parts, background and the panel type's own entries, such as a chart's
 * options. It is the whole menu of a tile shown outside a dashboard.
 */
export function useContentTileActions(id: string, panel: SavedPanel): MenuAction[] {
    const { panels, disabledReasonFor, onEdit, tileActions, refreshTile, showEditor } = useDashboard()
    const definition = findPanel(panels, panel.type)
    const actions = useTileImageActions(id)
    if (definition?.Editor) {
        actions.unshift({
            key: 'edit',
            label: 'Edit',
            dataAttr: 'dashboard-v2-tile-edit',
            disabledReason: disabledReasonFor('setPanelConfig'),
            onSelect: () => {
                // pinned: analytics event and property names. Renaming them breaks the insights that read them.
                posthog.capture('dashboard v2 tile editor opened', { panel_type: panel.type })
                showEditor(id)
            },
        })
    }
    if (definition?.refreshable(panel)) {
        actions.unshift({
            key: 'refresh',
            label: 'Refresh',
            dataAttr: 'dashboard-v2-tile-refresh',
            group: 'view',
            disabledReason: null,
            onSelect: () => refreshTile(id),
        })
    }
    const show = showAction(TILE_SHOW, [{ id, panel }], panels, disabledReasonFor('setTilesAppearance'), onEdit)
    if (show) {
        actions.push(show)
    }
    const backgroundColor = backgroundColorAction(
        TILE_BACKGROUND_COLOR,
        [{ id, panel }],
        panels,
        disabledReasonFor('setTilesAppearance'),
        onEdit
    )
    if (backgroundColor) {
        actions.push(backgroundColor)
    }
    const colorTheme = useTileColorThemeAction(id, panel)
    if (colorTheme) {
        actions.push(colorTheme)
    }
    let withPanel = actions
    // It runs while the tile renders, outside any error boundary, so a throw here would break the dashboard.
    try {
        withPanel =
            definition?.menuActions?.(actions, {
                panel,
                setConfig: (config) => onEdit({ edit: 'setPanelConfig', id, config }),
                disabledReason: disabledReasonFor('setPanelConfig'),
            }) ?? actions
    } catch (error) {
        // pinned: error tracking tag, kept from when panels were called widgets.
        posthog.captureException(error, { tag: 'dashboards-v2-widget' })
    }
    // The host runs last, so it has the final say on its page, such as hiding an entry a panel type added.
    return tileActions ? tileActions(withPanel, { id, panel }) : withPanel
}

/**
 * What a person can do to where a content tile sits on the dashboard: its slideshow, its tab, a copy, and removing it.
 * A tile that is not movable gets only the copy, and only when its panel type allows one.
 */
export function useContentTilePlacementActions(id: string, panel: SavedPanel): MenuAction[] {
    const { dashboard, activeTab, panels, disabledReasonFor, onEdit, tilePlacementActions, showSlideshow } =
        useDashboard()
    const panelType = findPanel(panels, panel.type)
    const movable = panelType?.movable(panel) ?? true
    const duplicable = panelType?.duplicable(panel) ?? true
    if (!movable && !duplicable) {
        return NO_ACTIONS
    }
    const otherTabs = gridTabs(dashboard).filter((tab) => tab.id !== activeTab.id)
    const actions: MenuAction[] = []
    if (movable) {
        actions.push({
            key: 'slideshow',
            label: 'Slideshow',
            dataAttr: 'dashboard-v2-tile-slideshow-open',
            group: 'view',
            disabledReason: null,
            onSelect: () => showSlideshow(id),
        })
    }
    if (movable && otherTabs.length > 0) {
        actions.push({
            key: 'move',
            label: 'Move to tab',
            dataAttr: 'dashboard-v2-tile-move-to-tab',
            group: 'dashboard',
            disabledReason: disabledReasonFor('moveTile'),
            submenu: otherTabs.map((tab) => ({
                key: tab.id,
                label: tab.title,
                dataAttr: 'dashboard-v2-tile-move-to-tab-item',
                disabledReason: disabledReasonFor('moveTile'),
                onSelect: () => onEdit({ edit: 'moveTile', id, grid: tab.id }),
            })),
        })
        actions.push({
            key: 'add-to-tab',
            label: 'Also show on tab',
            dataAttr: 'dashboard-v2-tile-add-to-tab',
            group: 'dashboard',
            disabledReason: disabledReasonFor('addToGrid'),
            submenu: otherTabs.map((tab) => {
                // A tab already showing this panel is ticked, and picking it again takes the panel off that tab.
                const shown = panel.ref ? everyTile(tab.tiles).find((tile) => panelRef(tile) === panel.ref) : undefined
                return {
                    key: tab.id,
                    label: tab.title,
                    dataAttr: 'dashboard-v2-tile-add-to-tab-item',
                    checked: !!shown,
                    disabledReason: disabledReasonFor(shown ? 'removeTile' : 'addToGrid'),
                    onSelect: () =>
                        onEdit(shown ? { edit: 'removeTile', id: shown.id } : { edit: 'addToGrid', id, grid: tab.id }),
                }
            }),
        })
    }
    if (duplicable) {
        actions.push({
            key: 'duplicate',
            label: 'Duplicate',
            dataAttr: 'dashboard-v2-tile-duplicate',
            group: 'dashboard',
            disabledReason: disabledReasonFor('duplicateTile'),
            onSelect: () => onEdit({ edit: 'duplicateTile', id }),
        })
    }
    if (movable) {
        actions.push({
            key: 'remove',
            label: 'Remove tile',
            dataAttr: 'dashboard-v2-tile-remove',
            disabledReason: disabledReasonFor('removeTile'),
            destructive: true,
            onSelect: () => onEdit({ edit: 'removeTile', id }),
        })
    }
    return tilePlacementActions ? tilePlacementActions(actions, { id, panel }) : actions
}

const NO_ACTIONS: MenuAction[] = []

function leftOutMessage(leftOut: Tile[]): string {
    const names = leftOut.map((tile) => tile.panel.title || 'an untitled tile').join(', ')
    const what =
        leftOut.length === 1 ? "1 tile that can't be duplicated" : `${leftOut.length} tiles that can't be duplicated`
    return `Section duplicated without ${what}: ${names}.`
}

// pinned: `dashboard-v2-tile-parts` data-attrs shipped before border joined this menu.
const TILE_SHOW = { key: 'parts', label: 'Show', dataAttr: 'dashboard-v2-tile-parts' }
const TILE_COLOR_THEME = { key: 'color-theme', label: 'Color theme', dataAttr: 'dashboard-v2-tile-color-theme' }

/** A tile or section's own theme, over the one it sits in. */
function useTileColorThemeAction(id: string, panel: SavedPanel | SectionPanel): MenuAction | null {
    const { disabledReasonFor, onEdit } = useDashboard()
    const { themes } = useAppearance()
    return colorThemeAction({
        menu: TILE_COLOR_THEME,
        themes,
        current: panel.appearance?.colorTheme,
        defaultLabel: 'Default',
        disabledReason: disabledReasonFor('setTilesAppearance'),
        onPick: (themeId) => onEdit({ edit: 'setTilesAppearance', ids: [id], appearance: { colorTheme: themeId } }),
    })
}

const TILE_BACKGROUND_COLOR = {
    key: 'background-color',
    label: 'Background',
    dataAttr: 'dashboard-v2-tile-background-color',
}

function useTileImageActions(id: string): MenuAction[] {
    const { dashboard, downloadImage, copyImage, downloadingImage } = useDashboard()
    return exportActions({
        downloadLabel: 'Download as',
        copyLabel: 'Copy as',
        dataAttrPrefix: 'dashboard-v2-tile',
        making: downloadingImage,
        download: (format) => downloadImage(format, id),
        copy: () => copyImage(id),
        data: jsonEntries({
            dataAttrPrefix: 'dashboard-v2-tile',
            section: 'Data',
            document: () => tileDocument(dashboard, id),
        }),
    })
}

const AUTO_LAYOUT_COLUMNS = [1, 2, 3, 4]

function autoLayoutAction(
    id: string,
    disabledReason: string | null,
    onEdit: (edit: DashboardEdit) => void
): MenuAction {
    return {
        key: 'auto-layout',
        label: 'Auto layout',
        dataAttr: 'dashboard-v2-section-auto-layout',
        disabledReason,
        group: 'display',
        submenu: AUTO_LAYOUT_COLUMNS.map((columns) => ({
            key: String(columns),
            label: columns === 1 ? '1 column' : `${columns} columns`,
            dataAttr: 'dashboard-v2-section-auto-layout-item',
            disabledReason,
            keepOpen: true,
            onSelect: () => onEdit({ edit: 'autoLayout', grid: id, columns }),
        })),
    }
}

export function useSectionActions(id: string, panel: SectionPanel, onStartRename: () => void): MenuAction[] {
    const { panels, disabledReasonFor, onEdit, tileActions } = useDashboard()
    const imageEntries = useTileImageActions(id)
    const show = showAction(TILE_SHOW, [{ id, panel }], panels, disabledReasonFor('setTilesAppearance'), onEdit)
    const backgroundColor = backgroundColorAction(
        TILE_BACKGROUND_COLOR,
        [{ id, panel }],
        panels,
        disabledReasonFor('setTilesAppearance'),
        onEdit
    )
    const colorTheme = useTileColorThemeAction(id, panel)
    const actions: MenuAction[] = [
        {
            key: 'rename',
            label: 'Rename',
            dataAttr: 'dashboard-v2-section-menu-rename',
            disabledReason: disabledReasonFor('updateSection'),
            onSelect: onStartRename,
        },
        ...imageEntries,
        autoLayoutAction(id, disabledReasonFor('autoLayout'), onEdit),
        ...(show ? [show] : []),
        ...(backgroundColor ? [backgroundColor] : []),
        ...(colorTheme ? [colorTheme] : []),
    ]
    return tileActions ? tileActions(actions, { id, panel }) : actions
}

/** `onConfirmRemove` asks the person first. It is called for a section that holds tiles, which go with it. */
export function useSectionPlacementActions(id: string, panel: SectionPanel, onConfirmRemove: () => void): MenuAction[] {
    const { panels, disabledReasonFor, onEdit, tilePlacementActions } = useDashboard()
    const empty = panel.tiles.length === 0
    const duplicate = (): void => {
        const leftOut = everyTile(panel.tiles).filter(
            ({ panel: inner }) => !isSectionPanel(inner) && findPanel(panels, inner.type)?.duplicable(inner) === false
        )
        onEdit({ edit: 'duplicateTile', id, without: leftOut.map((tile) => tile.id) })
        if (leftOut.length > 0) {
            lemonToast.info(leftOutMessage(leftOut))
        }
    }
    const actions: MenuAction[] = [
        {
            key: 'duplicate',
            label: 'Duplicate',
            dataAttr: 'dashboard-v2-section-duplicate',
            group: 'dashboard',
            disabledReason: disabledReasonFor('duplicateTile'),
            onSelect: duplicate,
        },
        {
            key: 'remove',
            label: empty ? 'Remove section' : 'Remove section and its tiles',
            dataAttr: 'dashboard-v2-section-remove',
            disabledReason: disabledReasonFor('removeTile'),
            destructive: true,
            onSelect: empty ? () => onEdit({ edit: 'removeTile', id }) : onConfirmRemove,
        },
    ]
    return tilePlacementActions ? tilePlacementActions(actions, { id, panel }) : actions
}
