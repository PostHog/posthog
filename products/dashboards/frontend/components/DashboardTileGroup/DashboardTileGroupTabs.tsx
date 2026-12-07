import { IconPlusSmall } from '@posthog/icons'
import { Button, Skeleton, Tabs, TabsContent, TabsList, TabsTrigger } from '@posthog/quill'

import type { DashboardWidgetPlacementDestination } from 'lib/components/Cards/InsightCard/DashboardWidgetPlacementMenu'
import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { cn } from 'lib/utils/css-classes'

import type { TileGroupDisplay } from '~/types'

import { type DashboardSection, getTileGroupLabel } from '../../dashboardTileSections'
import { DashboardTileGroupEmptyTab } from './DashboardTileGroupEmptyTab'
import { type DashboardTileGroupMenuActions, hasTileGroupMenuActions } from './DashboardTileGroupMenuOverlay'
import { DashboardTileGroupMoveButtons, type TileGroupMoveActions } from './DashboardTileGroupMoveButtons'
import { DashboardTileGroupTitleInput } from './DashboardTileGroupTitleInput'
import { QuillDashboardTileGroupContextMenu } from './QuillDashboardTileGroupContextMenu'
import { QuillDashboardTileGroupMenu } from './QuillDashboardTileGroupMenu'
import { TileGroupColorDot } from './TileGroupColorDot'

interface DashboardTileGroupTabsProps {
    sections: DashboardSection[]
    activeSectionKey: string
    onSelect: (sectionKey: string) => void
    onRenameGroup?: (groupKey: string, title: string) => void
    renamingGroupKey?: string | null
    onRenamingGroupKeyChange?: (groupKey: string | null) => void
    getMoveActions?: (groupKey: string) => TileGroupMoveActions | undefined
    onRemoveGroup?: (groupKey: string) => void
    copyToDestinations?: DashboardWidgetPlacementDestination[]
    onCopyGroupToDashboard?: (groupKey: string, dashboardId: number, dashboardName: string) => void
    copyLoading?: boolean
    onChangeGroupDisplay?: (groupDisplay: TileGroupDisplay) => void
    getAddTileOptions?: (groupKey: string) => DashboardTileGroupMenuActions['addTileOptions']
    getEmptyGroupAddAction?: (groupKey: string) => React.ReactNode
    onAddGroup?: () => void
    loading?: boolean
    /**
     * Offset in pixels to pin the tab bar at while the tiles scroll, usually the bottom of the scene's sticky bar.
     * Left unset, the tab bar scrolls away with the tiles.
     */
    stickyTop?: number
    children: React.ReactNode
}

export function DashboardTileGroupTabs({
    sections,
    activeSectionKey,
    onSelect,
    onRenameGroup,
    renamingGroupKey = null,
    onRenamingGroupKeyChange,
    getMoveActions,
    onRemoveGroup,
    copyToDestinations,
    onCopyGroupToDashboard,
    copyLoading,
    onChangeGroupDisplay,
    getEmptyGroupAddAction,
    getAddTileOptions,
    onAddGroup,
    loading = false,
    stickyTop,
    children,
}: DashboardTileGroupTabsProps): JSX.Element {
    const activeSection = sections.find((section) => section.key === activeSectionKey)
    // Next to group tabs, "Overview" can repeat a group's own title, so the tab of tiles outside any group is "Other".
    const ungroupedTabLabel = sections.some((section) => section.kind === 'group') ? 'Other' : 'Overview'

    const getMenuActions = (section: DashboardSection | undefined): DashboardTileGroupMenuActions => {
        if (section?.kind !== 'group') {
            return { groupDisplay: 'tabs', onChangeGroupDisplay }
        }
        const { groupKey } = section
        return {
            groupDisplay: 'tabs',
            addTileOptions: getAddTileOptions?.(groupKey),
            onStartRename:
                onRenameGroup && onRenamingGroupKeyChange ? () => onRenamingGroupKeyChange(groupKey) : undefined,
            onRemove: onRemoveGroup ? () => onRemoveGroup(groupKey) : undefined,
            groupHasTiles: section.tiles.length > 0,
            onChangeGroupDisplay,
            copyToDestinations,
            onCopyToDashboard:
                section.tiles.length > 0 && onCopyGroupToDashboard
                    ? (dashboardId, dashboardName) => onCopyGroupToDashboard(groupKey, dashboardId, dashboardName)
                    : undefined,
            copyLoading,
        }
    }

    const activeMenuActions = getMenuActions(activeSection)
    const activeMoveActions = activeSection?.kind === 'group' ? getMoveActions?.(activeSection.groupKey) : undefined

    return (
        <Tabs
            value={activeSectionKey}
            onValueChange={(value) => onSelect(String(value))}
            render={<section data-attr="dashboard-tile-group-tabs" />}
        >
            {loading ? (
                <Skeleton className="h-9 w-64" aria-label="Loading dashboard tabs" />
            ) : (
                <div
                    className={cn(
                        'group/tile-group-tabs flex items-center gap-1 border-b',
                        // Pin from the same breakpoint as `SceneStickyBar`, so narrow scenes keep their height for tiles.
                        // The background hides tiles scrolling underneath; z-10 keeps it below the filter bar's z-20.
                        stickyTop !== undefined && '@2xl/main-content:sticky z-10 bg-primary'
                    )}
                    // The offset is measured at runtime, so it can't be a utility class.
                    // eslint-disable-next-line react/forbid-dom-props
                    style={stickyTop !== undefined ? { top: stickyTop } : undefined}
                    data-attr="dashboard-tile-group-tabs-bar"
                >
                    <div className="flex min-w-0 items-center gap-1 overflow-x-auto">
                        <TabsList variant="line">
                            {sections.map((section) =>
                                section.kind === 'group' && section.groupKey === renamingGroupKey && onRenameGroup ? (
                                    // An input can't sit inside the tab's button, so the tab gives way to the field while renaming.
                                    <span
                                        key={section.key}
                                        className="inline-flex flex-none items-center px-1.5 font-medium"
                                    >
                                        <DashboardTileGroupTitleInput
                                            initialTitle={section.group.title ?? ''}
                                            placeholder={getTileGroupLabel({}, section.tiles.length)}
                                            onSave={(title) => onRenameGroup(section.groupKey, title)}
                                            onDone={() => onRenamingGroupKeyChange?.(null)}
                                            // Inside quill's scope `rounded` reads quill's larger --radius, so match the tab buttons.
                                            className="rounded-sm"
                                        />
                                    </span>
                                ) : (
                                    <TabsTrigger key={section.key} value={section.key} className="flex-none">
                                        {section.kind === 'group' ? (
                                            <QuillDashboardTileGroupContextMenu
                                                className="flex items-center gap-2"
                                                onDoubleClick={
                                                    onRenameGroup && onRenamingGroupKeyChange
                                                        ? () => onRenamingGroupKeyChange(section.groupKey)
                                                        : undefined
                                                }
                                                {...getMenuActions(section)}
                                            >
                                                {section.group.color && (
                                                    <TileGroupColorDot color={section.group.color} />
                                                )}
                                                {/* Long titles cut off so one tab can't push the others out of the bar. */}
                                                <Tooltip title={section.group.title || undefined}>
                                                    <span className="max-w-50 truncate">
                                                        {getTileGroupLabel(section.group, section.tiles.length)}
                                                    </span>
                                                </Tooltip>
                                            </QuillDashboardTileGroupContextMenu>
                                        ) : (
                                            ungroupedTabLabel
                                        )}
                                    </TabsTrigger>
                                )
                            )}
                        </TabsList>
                        {onAddGroup && (
                            <Button
                                size="icon-xs"
                                aria-label="Add tab"
                                tooltip="Add tab"
                                onClick={onAddGroup}
                                data-attr="dashboard-tile-group-tabs-add"
                            >
                                <IconPlusSmall />
                            </Button>
                        )}
                    </div>
                    {(activeMoveActions || hasTileGroupMenuActions(activeMenuActions)) && (
                        <div className="ml-auto flex shrink-0 items-center gap-1">
                            {activeMoveActions && activeSection?.kind === 'group' && (
                                <DashboardTileGroupMoveButtons
                                    groupDisplay="tabs"
                                    moveActions={activeMoveActions}
                                    groupHasTiles={activeSection.tiles.length > 0}
                                    className="opacity-0 transition-opacity focus-within:opacity-100 group-hover/tile-group-tabs:opacity-100 motion-reduce:transition-none"
                                />
                            )}
                            {hasTileGroupMenuActions(activeMenuActions) && (
                                <QuillDashboardTileGroupMenu {...activeMenuActions} />
                            )}
                        </div>
                    )}
                </div>
            )}
            <TabsContent value={activeSectionKey}>
                {loading && activeSection?.tiles.length === 0 ? (
                    <Skeleton className="h-64 w-full" aria-label="Loading dashboard tab" />
                ) : activeSection?.kind === 'group' && activeSection.tiles.length === 0 ? (
                    <DashboardTileGroupEmptyTab
                        addAction={getEmptyGroupAddAction?.(activeSection.groupKey)}
                        onRemove={activeMenuActions.onRemove}
                    />
                ) : (
                    children
                )}
            </TabsContent>
        </Tabs>
    )
}
