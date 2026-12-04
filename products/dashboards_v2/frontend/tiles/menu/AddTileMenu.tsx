import posthog from 'posthog-js'

import { IconPlus } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { useDashboard } from '../../dashboard/core/dashboardContext'
import type { DashboardEdit } from '../../dashboard/edits/dashboardEdits'
import type { PanelType } from '../../panels/core/panelDefinition'

const DEFAULT_GROUP = 'Add a tile'

/** The panels' add options under their headings, in the order each heading first appears. */
function addTileGroups(
    panels: PanelType[]
): { label: string; options: (PanelType['addTileOptions'][number] & { type: string })[] }[] {
    const groups = new Map<string, (PanelType['addTileOptions'][number] & { type: string })[]>()
    for (const { type, addTileOptions } of panels) {
        for (const option of addTileOptions) {
            const label = option.group ?? DEFAULT_GROUP
            groups.set(label, [...(groups.get(label) ?? []), { ...option, type }])
        }
    }
    return [...groups].map(([label, options]) => ({ label, options }))
}

export function AddTileMenu({
    gridId,
    label,
    variant = label ? 'outline' : 'default',
}: {
    gridId: string
    label?: string
    variant?: 'primary' | 'outline' | 'default'
}): JSX.Element {
    const { panels, onEdit } = useDashboard()
    const addTile = (panel: Extract<DashboardEdit, { edit: 'addTile' }>['panel']): void => {
        onEdit({ edit: 'addTile', grid: gridId, panel })
        // pinned: analytics property name, kept from when panels were called widgets.
        posthog.capture('dashboard v2 tile added', { widget_type: panel.type })
    }
    const groups = addTileGroups(panels)
    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={
                    <Button
                        size={label ? 'sm' : 'icon-xs'}
                        variant={variant}
                        tooltip={label ? undefined : 'Add'}
                        aria-label="Add"
                        data-attr="dashboard-v2-add"
                    />
                }
            >
                <IconPlus />
                {label}
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
                {groups.map(({ label: groupLabel, options }) => (
                    <DropdownMenuGroup key={groupLabel}>
                        <DropdownMenuLabel>{groupLabel}</DropdownMenuLabel>
                        {options.map(({ type, label: itemLabel, create }) => (
                            <DropdownMenuItem key={`${type}-${itemLabel}`} onClick={() => addTile(create())}>
                                {itemLabel}
                            </DropdownMenuItem>
                        ))}
                        <DropdownMenuSeparator />
                    </DropdownMenuGroup>
                ))}
                <DropdownMenuGroup>
                    <DropdownMenuLabel>Layout</DropdownMenuLabel>
                    <DropdownMenuItem
                        onClick={() => addTile({ type: 'section', title: 'Untitled section', tiles: [] })}
                    >
                        Section
                    </DropdownMenuItem>
                </DropdownMenuGroup>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
