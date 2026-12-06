import { IconCollapse, IconEllipsis, IconExpand, IconTrash } from '@posthog/icons'
import { Button, DropdownMenu, DropdownMenuContent, DropdownMenuTrigger } from '@posthog/quill'

import { QuillMenuItems } from 'lib/ui/Menus/QuillMenuItems'

import type { NotebookComponentActionsProps } from './NotebookComponentActions'

export function QuillNotebookComponentActions({
    showCollapseToggle,
    hasOpenComponentPanel,
    onToggleAllPanels,
    menuItems,
    onDelete,
}: NotebookComponentActionsProps): JSX.Element {
    const collapseLabel = hasOpenComponentPanel ? 'Collapse' : 'Expand'
    return (
        <>
            {showCollapseToggle ? (
                <Button size="icon" aria-label={collapseLabel} tooltip={collapseLabel} onClick={onToggleAllPanels}>
                    {hasOpenComponentPanel ? <IconCollapse /> : <IconExpand />}
                </Button>
            ) : null}
            {menuItems ? (
                <DropdownMenu>
                    <DropdownMenuTrigger
                        render={<Button size="icon" aria-label="More actions" tooltip="More actions" />}
                    >
                        <IconEllipsis />
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                        <QuillMenuItems items={menuItems} />
                    </DropdownMenuContent>
                </DropdownMenu>
            ) : null}
            {onDelete ? (
                <Button size="icon" variant="default" aria-label="Delete component" tooltip="Delete" onClick={onDelete}>
                    <IconTrash />
                </Button>
            ) : null}
        </>
    )
}
