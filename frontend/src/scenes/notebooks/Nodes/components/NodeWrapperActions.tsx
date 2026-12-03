import { IconCollapse, IconEllipsis, IconExpand, IconPencil } from '@posthog/icons'
import { LemonButton, LemonMenu, LemonMenuItems } from '@posthog/lemon-ui'
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuTrigger,
    Toolbar,
    ToolbarButton,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { QuillMenuItems } from 'lib/ui/Menus/QuillMenuItems'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

type NodeWrapperActionsProps = {
    /** Shown when the node has a settings panel and the notebook is editable. */
    onToggleEditing?: () => void
    isEditing: boolean
    /** Shown when the node can collapse its output. */
    onToggleExpanded?: () => void
    expanded: boolean
    menuItems: LemonMenuItems | null
}

/** The edit, expand and more buttons at the end of a widget node's title row. */
export function NodeWrapperActions({
    onToggleEditing,
    isEditing,
    onToggleExpanded,
    expanded,
    menuItems,
}: NodeWrapperActionsProps): JSX.Element {
    const quillSurface = useQuillSurface()
    const editLabel = isEditing ? 'Hide editor' : 'Show editor and settings'
    const expandLabel = expanded ? 'Hide output' : 'Show output'

    if (quillSurface) {
        return (
            <Toolbar data-quill aria-label="Node actions" className="flex gap-1">
                {onToggleEditing ? (
                    <ToolbarButton
                        size="icon"
                        aria-label={editLabel}
                        tooltip={editLabel}
                        pressed={isEditing}
                        onClick={onToggleEditing}
                        data-attr="notebook-node-edit-settings"
                    >
                        <IconPencil />
                    </ToolbarButton>
                ) : null}
                {onToggleExpanded ? (
                    <ToolbarButton
                        size="icon"
                        aria-label={expandLabel}
                        tooltip={expandLabel}
                        onClick={onToggleExpanded}
                    >
                        {expanded ? <IconCollapse /> : <IconExpand />}
                    </ToolbarButton>
                ) : null}
                {menuItems ? (
                    <DropdownMenu>
                        <Tooltip>
                            <TooltipTrigger
                                delay={0}
                                render={
                                    <DropdownMenuTrigger
                                        render={<ToolbarButton size="icon" aria-label="More actions" />}
                                    />
                                }
                            >
                                <IconEllipsis />
                            </TooltipTrigger>
                            <TooltipContent>More actions</TooltipContent>
                        </Tooltip>
                        <DropdownMenuContent align="end">
                            <QuillMenuItems items={menuItems} />
                        </DropdownMenuContent>
                    </DropdownMenu>
                ) : null}
            </Toolbar>
        )
    }

    return (
        <div className="flex deprecated-space-x-1">
            {onToggleEditing ? (
                <LemonButton
                    onClick={onToggleEditing}
                    size="small"
                    icon={<IconPencil />}
                    active={isEditing}
                    tooltip={editLabel}
                    data-attr="notebook-node-edit-settings"
                />
            ) : null}

            {onToggleExpanded && (
                <LemonButton
                    onClick={onToggleExpanded}
                    size="small"
                    icon={expanded ? <IconCollapse /> : <IconExpand />}
                    tooltip={expandLabel}
                />
            )}

            {menuItems ? (
                <LemonMenu items={menuItems} placement="bottom-end">
                    <LemonButton icon={<IconEllipsis />} size="small" tooltip="More actions" />
                </LemonMenu>
            ) : null}
        </div>
    )
}
