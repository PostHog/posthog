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
import { isSectionPanel } from '../../dashboard/document/dashboardTypes'
import { type DashboardEdit, newId } from '../../dashboard/edits/dashboardEdits'
import { findPanel } from '../../panels/core/panelSpec'

export function AddTileMenu({
    gridId,
    label,
    variant = label ? 'outline' : 'default',
}: {
    gridId: string
    label?: string
    variant?: 'primary' | 'outline' | 'default'
}): JSX.Element {
    const { dashboard, panels, onEdit, showEditor } = useDashboard()
    const addTile = (panel: Extract<DashboardEdit, { edit: 'addTile' }>['panel']): void => {
        const id = newId(dashboard, isSectionPanel(panel) ? 'section' : 'tile')
        onEdit({ edit: 'addTile', grid: gridId, panel, id })
        if (!isSectionPanel(panel) && findPanel(panels, panel.type)?.Editor) {
            showEditor(id, true)
        }
        // pinned: analytics property name, kept from when panels were called widgets.
        posthog.capture('dashboard v2 tile added', { widget_type: panel.type })
    }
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
                <DropdownMenuGroup>
                    <DropdownMenuLabel>Add a tile</DropdownMenuLabel>
                    {panels.flatMap(({ type, addTileOptions }) =>
                        addTileOptions.map(({ label: itemLabel, create }) => (
                            <DropdownMenuItem key={`${type}-${itemLabel}`} onClick={() => addTile(create())}>
                                {itemLabel}
                            </DropdownMenuItem>
                        ))
                    )}
                </DropdownMenuGroup>
                <DropdownMenuSeparator />
                <DropdownMenuItem onClick={() => addTile({ type: 'section', title: 'Untitled section', tiles: [] })}>
                    Section
                </DropdownMenuItem>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
