import { type Tile, isSectionPanel } from '../../dashboard/document/dashboardTypes'
import type { PresentationEdit } from '../../dashboard/edits/presentationEdits'
import type { MenuAction } from '../../menu/menuAction'
import { ACCENT_COLOR_KEYS, ACCENT_COLORS, HEX_COLOR } from '../../panels/core/accentColors'
import type { ColorTheme } from '../../panels/core/colorThemes'
import { type PanelType, panelSlots } from '../../panels/core/panelDefinition'
import { type TileDescriptionMode, shownDescription } from '../../panels/core/panelSchema'
import { findPanel } from '../../panels/core/panelSpec'
import { NO_BACKGROUND, showsBorder } from '../core/tileAppearance'
import { hasPart, showsPart } from '../core/tileParts'

type TileSetting = 'header' | 'footer' | 'border'
type MenuHead = Pick<MenuAction, 'key' | 'label' | 'dataAttr'>

const SETTINGS: { setting: TileSetting; label: string }[] = [
    { setting: 'header', label: 'Header' },
    { setting: 'footer', label: 'Footer' },
    { setting: 'border', label: 'Border' },
]

/** Null when the setting does not apply to the tile. */
function settingOn({ panel }: Pick<Tile, 'panel'>, setting: TileSetting, panels: PanelType[]): boolean | null {
    if (setting === 'border') {
        return showsBorder(panel)
    }
    if (isSectionPanel(panel)) {
        return null
    }
    const definition = findPanel(panels, panel.type)
    return hasPart(panel, setting, panelSlots(definition)) ? showsPart(panel, setting) : null
}

function settingEdit(ids: string[], setting: TileSetting, shown: boolean): PresentationEdit {
    if (setting === 'header' || setting === 'footer') {
        return { edit: 'setTilesParts', ids, parts: { [setting]: shown } }
    }
    return { edit: 'setTilesAppearance', ids, appearance: { [setting]: shown } }
}

/** Each setting is ticked while it is on for every tile it applies to. A tile's description choices follow under their own heading. */
export function showAction(
    menu: MenuHead,
    tiles: Pick<Tile, 'id' | 'panel'>[],
    panels: PanelType[],
    disabledReason: string | null,
    onEdit: (edit: PresentationEdit) => void
): MenuAction | null {
    const submenu = SETTINGS.flatMap(({ setting, label }): MenuAction[] => {
        const applies = tiles.flatMap((tile) => {
            const on = settingOn(tile, setting, panels)
            return on === null ? [] : [{ id: tile.id, on }]
        })
        if (applies.length === 0) {
            return []
        }
        const allOn = applies.every(({ on }) => on)
        return [
            {
                key: setting,
                label,
                dataAttr: `${menu.dataAttr}-${setting}`,
                disabledReason,
                checked: allOn,
                onSelect: () =>
                    onEdit(
                        settingEdit(
                            applies.map(({ id }) => id),
                            setting,
                            !allOn
                        )
                    ),
            },
        ]
    })
    const entries = [...submenu, ...descriptionChoices(menu, tiles, disabledReason, onEdit)]
    if (entries.length === 0) {
        return null
    }
    return { ...menu, group: 'display', disabledReason, submenu: entries }
}

export function backgroundColorAction(
    menu: MenuHead,
    tiles: Pick<Tile, 'id' | 'panel'>[],
    panels: PanelType[],
    disabledReason: string | null,
    onEdit: (edit: PresentationEdit) => void
): MenuAction | null {
    const applies = tiles.flatMap(({ id, panel }) => {
        const allowed =
            isSectionPanel(panel) || findPanel(panels, panel.type)?.allowedCustomizations?.includes('backgroundColor')
        return allowed ? [{ id, color: panel.appearance?.backgroundColor ?? null }] : []
    })
    if (applies.length === 0) {
        return null
    }
    const ids = applies.map(({ id }) => id)
    const current = applies.every(({ color }) => color === applies[0].color) ? applies[0].color : undefined
    const choices: { key: string; label: string; color: string | null }[] = [
        { key: 'default', label: 'Default', color: null },
        { key: 'none', label: 'None', color: NO_BACKGROUND },
        ...ACCENT_COLOR_KEYS.map((key) => ({ key, label: ACCENT_COLORS[key].label, color: ACCENT_COLORS[key].css })),
    ]
    return {
        ...menu,
        group: 'display',
        disabledReason,
        choice: true,
        customColor: {
            value: current && HEX_COLOR.test(current) ? current : null,
            onPick: (hex) => onEdit({ edit: 'setTilesAppearance', ids, appearance: { backgroundColor: hex } }),
        },
        submenu: choices.map(({ key, color, label }) => ({
            key,
            label,
            dataAttr: `${menu.dataAttr}-item`,
            disabledReason,
            checked: current === color,
            swatch: color === NO_BACKGROUND ? null : (color ?? 'var(--card)'),
            keepOpen: true,
            onSelect: () => onEdit({ edit: 'setTilesAppearance', ids, appearance: { backgroundColor: color } }),
        })),
    }
}

/**
 * A choice of the host's saved color themes. `current` is the picked theme, undefined when nothing is picked, or null
 * when the tiles picked different ones. `defaultLabel` names what charts use with nothing picked. Null without themes.
 */
export function colorThemeAction(
    menu: MenuHead,
    themes: ColorTheme[],
    current: number | string | undefined | null,
    defaultLabel: string,
    disabledReason: string | null,
    onPick: (themeId: number | string | null) => void
): MenuAction | null {
    if (themes.length === 0) {
        return null
    }
    const choice = (key: string, label: string, themeId: number | string | null): MenuAction => ({
        key,
        label,
        dataAttr: `${menu.dataAttr}-item`,
        disabledReason,
        checked: themeId === null ? current === undefined : current === themeId,
        keepOpen: true,
        onSelect: () => onPick(themeId),
    })
    return {
        ...menu,
        group: 'display',
        disabledReason,
        choice: true,
        submenu: [
            choice('default', defaultLabel, null),
            ...themes.map((theme) => choice(`theme-${theme.id}`, theme.name, theme.id)),
        ],
    }
}

/** The color theme menu for tiles and sections, which fall back to the dashboard's theme. */
export function tileColorThemeAction(
    menu: MenuHead,
    tiles: Pick<Tile, 'id' | 'panel'>[],
    themes: ColorTheme[],
    disabledReason: string | null,
    onEdit: (edit: PresentationEdit) => void
): MenuAction | null {
    const picked = tiles.map(({ panel }) => panel.appearance?.colorTheme)
    const current = picked.every((themeId) => themeId === picked[0]) ? picked[0] : null
    const ids = tiles.map(({ id }) => id)
    return colorThemeAction(menu, themes, current, 'Dashboard theme', disabledReason, (themeId) =>
        onEdit({ edit: 'setTilesAppearance', ids, appearance: { colorTheme: themeId } })
    )
}

const DESCRIPTION_MODES: { mode: TileDescriptionMode; label: string }[] = [
    { mode: 'icon', label: 'In an icon' },
    { mode: 'below', label: 'Below the title' },
    { mode: 'hidden', label: 'Hidden' },
]

/** One exclusive group in the Show submenu, for the tiles and sections that have a description. */
function descriptionChoices(
    menu: MenuHead,
    tiles: Pick<Tile, 'id' | 'panel'>[],
    disabledReason: string | null,
    onEdit: (edit: PresentationEdit) => void
): MenuAction[] {
    // The description sits in the header, so a tile whose header is off has nothing to choose. A section always shows
    // its header.
    const applies = tiles.flatMap(({ id, panel }) => {
        if (!panel.description || !(isSectionPanel(panel) || showsPart(panel, 'header'))) {
            return []
        }
        return [{ id, mode: shownDescription(panel).mode }]
    })
    if (applies.length === 0) {
        return []
    }
    const ids = applies.map(({ id }) => id)
    return DESCRIPTION_MODES.map(({ mode, label }) => ({
        key: `description-${mode}`,
        label,
        section: 'Description',
        exclusive: true,
        dataAttr: `${menu.dataAttr}-description`,
        disabledReason,
        checked: applies.every((tile) => tile.mode === mode),
        onSelect: () =>
            onEdit({ edit: 'setTilesAppearance', ids, appearance: { description: mode === 'icon' ? null : mode } }),
    }))
}
