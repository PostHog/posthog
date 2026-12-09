import { ReactElement } from 'react'

import { ButtonPrimitive } from 'lib/ui/Button/ButtonPrimitives'
import {
    ContextMenu,
    ContextMenuContent,
    ContextMenuGroup,
    ContextMenuItem,
    ContextMenuSeparator,
    ContextMenuTrigger,
} from 'lib/ui/ContextMenu/ContextMenu'

import { TableCellPosition } from './editorTypes'

export type TableCellMenuAction =
    | 'copy'
    | 'clear'
    | 'add_row_above'
    | 'add_row_below'
    | 'add_column_before'
    | 'add_column_after'
    | 'move_row_up'
    | 'move_row_down'
    | 'move_column_left'
    | 'move_column_right'
    | 'remove_row'
    | 'remove_column'

type TableCellMenuItem = {
    action: TableCellMenuAction
    label: string
    disabled?: boolean
    danger?: boolean
}

export function TableCellContextMenu({
    position,
    rowCount,
    columnCount,
    disabled,
    onAction,
    children,
}: {
    position: TableCellPosition
    rowCount: number
    columnCount: number
    disabled: boolean
    onAction: (position: TableCellPosition, action: TableCellMenuAction) => void
    children: ReactElement
}): JSX.Element {
    const isHeader = position.section === 'header'
    const groups: TableCellMenuItem[][] = [
        [
            { action: 'copy', label: 'Copy cell' },
            { action: 'clear', label: 'Clear cell' },
        ],
        [
            { action: 'add_row_above', label: 'Add row above', disabled: isHeader },
            { action: 'add_row_below', label: 'Add row below' },
            { action: 'add_column_before', label: 'Add column before' },
            { action: 'add_column_after', label: 'Add column after' },
        ],
        [
            { action: 'move_row_up', label: 'Move row up', disabled: isHeader || position.rowIndex === 0 },
            {
                action: 'move_row_down',
                label: 'Move row down',
                disabled: isHeader || position.rowIndex >= rowCount - 1,
            },
            { action: 'move_column_left', label: 'Move column left', disabled: position.columnIndex === 0 },
            {
                action: 'move_column_right',
                label: 'Move column right',
                disabled: position.columnIndex >= columnCount - 1,
            },
        ],
        [
            { action: 'remove_row', label: 'Remove row', disabled: isHeader, danger: true },
            { action: 'remove_column', label: 'Remove column', disabled: columnCount <= 1, danger: true },
        ],
    ]

    return (
        <ContextMenu>
            <ContextMenuTrigger asChild disabled={disabled}>
                {children}
            </ContextMenuTrigger>
            <ContextMenuContent className="click-outside-block w-fit min-w-[180px] rounded-sm bg-surface-popover text-xs">
                {groups.map((group, groupIndex) => (
                    <ContextMenuGroup key={groupIndex}>
                        {groupIndex > 0 ? <ContextMenuSeparator className="mx-0" /> : null}
                        {group.map((item) => (
                            <ContextMenuItem key={item.action} asChild disabled={item.disabled}>
                                <ButtonPrimitive
                                    menuItem
                                    size="xs"
                                    className="text-xs"
                                    variant={item.danger ? 'danger' : 'default'}
                                    disabled={item.disabled}
                                    onClick={() => onAction(position, item.action)}
                                    data-attr={`markdown-notebook-table-cell-menu-${item.action.replace(/_/g, '-')}`}
                                >
                                    {item.label}
                                </ButtonPrimitive>
                            </ContextMenuItem>
                        ))}
                    </ContextMenuGroup>
                ))}
            </ContextMenuContent>
        </ContextMenu>
    )
}
