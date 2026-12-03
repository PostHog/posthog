import { IconCollapse, IconEllipsis, IconExpand, IconTrash } from '@posthog/icons'
import { LemonButton, LemonMenu, LemonMenuItems } from '@posthog/lemon-ui'

import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { QuillNotebookComponentActions } from './QuillNotebookComponentActions'

export type NotebookComponentActionsProps = {
    showCollapseToggle: boolean
    hasOpenComponentPanel: boolean
    onToggleAllPanels: () => void
    /** Null when the block has no menu items to offer. */
    menuItems: LemonMenuItems | null
    /** Only set in edit mode. */
    onDelete?: () => void
}

export function NotebookComponentActions(props: NotebookComponentActionsProps): JSX.Element {
    const quillSurface = useQuillSurface()
    if (quillSurface) {
        return <QuillNotebookComponentActions {...props} />
    }

    const { showCollapseToggle, hasOpenComponentPanel, onToggleAllPanels, menuItems, onDelete } = props
    const collapseLabel = hasOpenComponentPanel ? 'Collapse' : 'Expand'
    return (
        <>
            {showCollapseToggle ? (
                <LemonButton
                    aria-label={collapseLabel}
                    size="xsmall"
                    icon={hasOpenComponentPanel ? <IconCollapse /> : <IconExpand />}
                    tooltip={collapseLabel}
                    onClick={onToggleAllPanels}
                />
            ) : null}
            {menuItems ? (
                <LemonMenu items={menuItems} placement="bottom-end">
                    <LemonButton
                        aria-label="More actions"
                        size="xsmall"
                        icon={<IconEllipsis />}
                        tooltip="More actions"
                    />
                </LemonMenu>
            ) : null}
            {onDelete ? (
                <LemonButton
                    aria-label="Delete component"
                    size="xsmall"
                    icon={<IconTrash />}
                    tooltip="Delete"
                    status="danger"
                    onClick={onDelete}
                />
            ) : null}
        </>
    )
}
