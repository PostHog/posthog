import { IconApps, IconClock, IconCopy, IconDownload, IconEllipsis, IconShare, IconTrash } from '@posthog/icons'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { ButtonPrimitive } from 'lib/ui/Button/ButtonPrimitives'
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuTrigger,
} from 'lib/ui/DropdownMenu/DropdownMenu'

import { NotebookLogicProps } from './Notebook/notebookLogic'
import { QuillNotebookMenu } from './QuillNotebookMenu'
import { useNotebookMenuActions } from './useNotebookMenuActions'

export function NotebookMenu({ shortId, inPanel }: NotebookLogicProps & { inPanel?: boolean }): JSX.Element {
    const menu = useNotebookMenuActions(shortId, inPanel)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (todayRailNav) {
        return <QuillNotebookMenu menu={menu} />
    }

    return (
        <DropdownMenu>
            <DropdownMenuTrigger asChild>
                <ButtonPrimitive iconOnly aria-label="Notebook options">
                    <IconEllipsis className="text-tertiary size-3 group-hover:text-primary z-10" />
                </ButtonPrimitive>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="center" side="bottom">
                <DropdownMenuGroup>
                    {menu.showAppBuilder && (
                        <DropdownMenuItem asChild>
                            <ButtonPrimitive
                                onClick={menu.openAppBuilder}
                                menuItem
                                data-attr="notebook-open-app-builder"
                            >
                                <IconApps />
                                App builder
                            </ButtonPrimitive>
                        </DropdownMenuItem>
                    )}
                    <DropdownMenuItem asChild>
                        <ButtonPrimitive onClick={menu.duplicate} menuItem>
                            <IconCopy />
                            Duplicate
                        </ButtonPrimitive>
                    </DropdownMenuItem>
                    <DropdownMenuItem asChild>
                        <ButtonPrimitive onClick={menu.downloadMarkdown} menuItem>
                            <IconDownload />
                            Download .md
                        </ButtonPrimitive>
                    </DropdownMenuItem>
                    <DropdownMenuItem asChild>
                        <ButtonPrimitive onClick={menu.copyMarkdown} menuItem>
                            <IconCopy />
                            Copy markdown
                        </ButtonPrimitive>
                    </DropdownMenuItem>
                    <DropdownMenuItem asChild>
                        <ButtonPrimitive onClick={menu.prepareImage} menuItem data-attr="notebook-export-png">
                            <IconDownload />
                            Download PNG
                        </ButtonPrimitive>
                    </DropdownMenuItem>
                    <DropdownMenuItem asChild>
                        <ButtonPrimitive onClick={menu.preparePrint} menuItem data-attr="notebook-print-pdf">
                            <IconDownload />
                            Print / save PDF
                        </ButtonPrimitive>
                    </DropdownMenuItem>
                    <DropdownMenuItem asChild>
                        <ButtonPrimitive onClick={menu.toggleHistory} menuItem>
                            <IconClock />
                            History
                        </ButtonPrimitive>
                    </DropdownMenuItem>
                    <DropdownMenuItem asChild>
                        <ButtonPrimitive
                            onClick={menu.share}
                            menuItem
                            disabledReasons={
                                menu.sharingDisabledReason ? { [menu.sharingDisabledReason]: true } : undefined
                            }
                        >
                            <IconShare />
                            Share
                        </ButtonPrimitive>
                    </DropdownMenuItem>

                    {menu.canDelete && (
                        <DropdownMenuItem asChild>
                            <ButtonPrimitive onClick={menu.remove} menuItem variant="danger">
                                <IconTrash />
                                Delete
                            </ButtonPrimitive>
                        </DropdownMenuItem>
                    )}
                </DropdownMenuGroup>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
