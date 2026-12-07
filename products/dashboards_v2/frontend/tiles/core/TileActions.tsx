import './TileActions.css'

import clsx from 'clsx'
import type { ReactNode } from 'react'

import { CardAction } from '@posthog/quill'

import { ActionContextMenuButton } from '../../menu/ActionContextMenu'
import { EditTileButton, type TileEditControl } from './EditTileButton'

/** The buttons at the end of a tile's or a section's header, followed by its menu button. */
export function TileActions({
    menu,
    editControl,
    alwaysVisible = false,
    className,
    children,
}: {
    menu: boolean
    editControl?: TileEditControl
    /** Left false, the actions show only while the tile is under the pointer, so a big dashboard stays quiet. */
    alwaysVisible?: boolean
    className?: string
    children?: ReactNode
}): JSX.Element {
    return (
        <CardAction className={clsx('TileActions', !alwaysVisible && 'TileActions--hover', className)}>
            {children}
            {editControl && <EditTileButton control={editControl} />}
            {menu && <ActionContextMenuButton />}
        </CardAction>
    )
}
