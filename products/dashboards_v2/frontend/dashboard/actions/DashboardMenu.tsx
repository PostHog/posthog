import { useMemo } from 'react'

import { IconEllipsis } from '@posthog/icons'
import { Button, DropdownMenu, DropdownMenuContent, DropdownMenuTrigger } from '@posthog/quill'

import { annotationMenuAction } from '../../annotations/annotationMenuAction'
import { useAnnotationsContext } from '../../annotations/annotationsContext'
import type { MenuAction } from '../../menu/menuAction'
import { DROPDOWN_PARTS, MenuActionList } from '../../menu/MenuActionList'
import { useAppearance } from '../../panels/core/appearance'
import { colorThemeAction, showAction } from '../../tiles/menu/appearanceActions'
import { useDashboard } from '../core/dashboardContext'
import { gridTabs } from '../document/dashboardTypes'
import { contentTilesInOrder, everyTile } from '../document/tileTree'
import { exportActions } from './dashboardImage'
import { exportDocument, jsonEntries } from './dashboardJson'

/**
 * The dashboard's own actions, after the host's `dashboardActions`.
 */
function useDashboardActions(): MenuAction[] {
    const {
        dashboard,
        activeTab,
        panels,
        disabledReasonFor,
        onEdit,
        downloadImage,
        downloadAllTabsImage,
        copyImage,
        downloadingImage,
        dashboardActions,
        filters,
        showSlideshow,
        showLockFilters,
        isBlank,
    } = useDashboard()
    const colorThemes = useAppearance().themes
    const hasAnnotations = useAnnotationsContext() !== null
    const hasFilterKinds = !!filters && filters.kinds.length > 0
    const showFilterBar = !!dashboard.showFilterBar
    const hasFilters = (dashboard.filters ?? []).length > 0
    // The image shows only the tab on screen, so with several tabs the menu says it is the tab.
    const severalTabs = gridTabs(dashboard).length > 1
    const downloadLabel = severalTabs ? 'Download tab as' : 'Download as'
    const copyLabel = severalTabs ? 'Copy tab as' : 'Copy as'
    const firstSlide = contentTilesInOrder(activeTab.tiles)[0]?.id
    return useMemo(() => {
        if (isBlank) {
            // Exports and display settings do nothing on a board with no tiles, so only the host's actions show.
            return dashboardActions ? dashboardActions([]) : []
        }
        const actions: MenuAction[] = []
        if (firstSlide) {
            actions.push({
                key: 'slideshow',
                label: 'Slideshow',
                dataAttr: 'dashboard-v2-slideshow-open',
                group: 'view',
                disabledReason: null,
                onSelect: () => showSlideshow(firstSlide),
            })
        }
        actions.push(
            ...exportActions({
                downloadLabel,
                copyLabel,
                dataAttrPrefix: 'dashboard-v2',
                making: downloadingImage,
                download: (format) => downloadImage(format),
                copy: () => copyImage(),
                downloadAll: gridTabs(dashboard).length > 1 ? downloadAllTabsImage : undefined,
                // The image is the tab on screen, but the JSON is always the whole dashboard.
                data: jsonEntries({
                    dataAttrPrefix: 'dashboard-v2',
                    section: severalTabs ? 'Whole dashboard' : 'Data',
                    document: () => exportDocument(dashboard),
                }),
            })
        )
        const appearance = showAction(
            { key: 'tab-appearance', label: 'All tiles', dataAttr: 'dashboard-v2-tab-appearance' },
            everyTile(activeTab.tiles),
            panels,
            disabledReasonFor('setTilesAppearance'),
            onEdit
        )
        if (appearance) {
            actions.push(appearance)
        }
        const colorTheme = colorThemeAction({
            menu: { key: 'color-theme', label: 'Color theme', dataAttr: 'dashboard-v2-color-theme' },
            themes: colorThemes,
            current: dashboard.colorTheme,
            defaultLabel: 'Default',
            disabledReason: disabledReasonFor('setColorTheme'),
            onPick: (themeId) => onEdit({ edit: 'setColorTheme', themeId }),
        })
        if (colorTheme) {
            actions.push(colorTheme)
        }
        if (hasAnnotations) {
            actions.push(
                annotationMenuAction({
                    dataAttr: 'dashboard-v2-annotations',
                    settings: dashboard.annotations,
                    disabledReason: disabledReasonFor('setAnnotations'),
                    onChange: (annotations) => onEdit({ edit: 'setAnnotations', annotations }),
                })
            )
        }
        const tooltipsReason = disabledReasonFor('setHoverTooltips')
        const hoverTooltips = dashboard.hoverTooltips ?? 'single'
        actions.push({
            key: 'hover-tooltips',
            label: 'Hover tooltips',
            dataAttr: 'dashboard-v2-hover-tooltips',
            group: 'display',
            disabledReason: tooltipsReason,
            choice: true,
            submenu: (
                [
                    ['single', 'Hovered chart only'],
                    ['all', 'Every chart at that time'],
                ] as const
            ).map(([tooltips, label]) => ({
                key: tooltips,
                label,
                dataAttr: 'dashboard-v2-hover-tooltips-item',
                disabledReason: tooltipsReason,
                checked: hoverTooltips === tooltips,
                keepOpen: true,
                onSelect: () => onEdit({ edit: 'setHoverTooltips', tooltips }),
            })),
        })
        if (hasFilterKinds) {
            actions.push({
                key: 'allow-filters',
                label: 'Show filter bar to everyone',
                dataAttr: 'dashboard-v2-allow-filters',
                group: 'filters',
                disabledReason: disabledReasonFor('setShowFilterBar'),
                checked: showFilterBar,
                onSelect: () => onEdit({ edit: 'setShowFilterBar', shown: !showFilterBar }),
            })
        }
        const lockReason = disabledReasonFor('setFilterLocked')
        if (showFilterBar && hasFilters && lockReason === null) {
            actions.push({
                key: 'lock-filters',
                label: 'Lock filters for viewers…',
                dataAttr: 'dashboard-v2-lock-filters',
                group: 'filters',
                disabledReason: null,
                onSelect: () => showLockFilters(true),
            })
        }
        return dashboardActions ? dashboardActions(actions) : actions
    }, [
        firstSlide,
        dashboard,
        showSlideshow,
        downloadLabel,
        copyLabel,
        severalTabs,
        downloadImage,
        downloadAllTabsImage,
        copyImage,
        downloadingImage,
        dashboardActions,
        activeTab.tiles,
        panels,
        disabledReasonFor,
        onEdit,
        hasFilterKinds,
        showFilterBar,
        hasFilters,
        showLockFilters,
        colorThemes,
        dashboard.colorTheme,
        hasAnnotations,
        isBlank,
    ])
}

export function DashboardMenu(): JSX.Element | null {
    const actions = useDashboardActions()
    if (actions.length === 0) {
        return null
    }
    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={
                    <Button size="icon-sm" tooltip="More" aria-label="More" data-attr="dashboard-v2-menu">
                        <IconEllipsis />
                    </Button>
                }
            />
            <DropdownMenuContent align="end">
                <MenuActionList actions={actions} parts={DROPDOWN_PARTS} />
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
