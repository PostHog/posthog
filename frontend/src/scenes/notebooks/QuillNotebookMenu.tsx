import { IconApps, IconClock, IconCopy, IconDownload, IconEllipsis, IconShare, IconTrash } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from '@posthog/quill'

import type { NotebookMenuActions } from './useNotebookMenuActions'

export function QuillNotebookMenu({ menu }: { menu: NotebookMenuActions }): JSX.Element {
    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={<Button size="icon" aria-label="Notebook options" tooltip="Notebook options" data-quill />}
            >
                <IconEllipsis />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="min-w-48">
                <DropdownMenuGroup>
                    {menu.showAppBuilder && (
                        <DropdownMenuItem onClick={menu.openAppBuilder} data-attr="notebook-open-app-builder">
                            <IconApps />
                            App builder
                        </DropdownMenuItem>
                    )}
                    <DropdownMenuItem onClick={menu.duplicate}>
                        <IconCopy />
                        Duplicate
                    </DropdownMenuItem>
                    <DropdownMenuItem onClick={menu.toggleHistory}>
                        <IconClock />
                        History
                    </DropdownMenuItem>
                    <DropdownMenuItem onClick={menu.share} disabledReason={menu.sharingDisabledReason ?? undefined}>
                        <IconShare />
                        Share…
                    </DropdownMenuItem>
                </DropdownMenuGroup>
                <DropdownMenuSeparator />
                <DropdownMenuGroup>
                    <DropdownMenuItem onClick={menu.downloadMarkdown}>
                        <IconDownload />
                        Download .md
                    </DropdownMenuItem>
                    <DropdownMenuItem onClick={menu.copyMarkdown}>
                        <IconCopy />
                        Copy markdown
                    </DropdownMenuItem>
                    <DropdownMenuItem onClick={menu.prepareImage} data-attr="notebook-export-png">
                        <IconDownload />
                        Download PNG
                    </DropdownMenuItem>
                    <DropdownMenuItem onClick={menu.preparePrint} data-attr="notebook-print-pdf">
                        <IconDownload />
                        Print / save PDF
                    </DropdownMenuItem>
                </DropdownMenuGroup>
                {menu.canDelete && (
                    <>
                        <DropdownMenuSeparator />
                        <DropdownMenuItem variant="destructive" onClick={menu.remove}>
                            <IconTrash />
                            Delete
                        </DropdownMenuItem>
                    </>
                )}
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
