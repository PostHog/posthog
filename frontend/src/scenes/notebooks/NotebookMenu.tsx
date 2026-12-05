import { IconEllipsis } from '@posthog/icons'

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
import { useNotebookMenuItems } from './useNotebookMenuItems'

export function NotebookMenu({ shortId, inPanel }: NotebookLogicProps & { inPanel?: boolean }): JSX.Element {
    const items = useNotebookMenuItems(shortId, inPanel)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    if (todayRailNav) {
        return <QuillNotebookMenu items={items} />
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
                    {items.map((item) => (
                        <DropdownMenuItem key={item.key} asChild>
                            <ButtonPrimitive
                                onClick={item.onClick}
                                menuItem
                                data-attr={item.dataAttr}
                                variant={item.danger ? 'danger' : undefined}
                                disabledReasons={item.disabledReason ? { [item.disabledReason]: true } : undefined}
                            >
                                {item.icon}
                                {item.label}
                            </ButtonPrimitive>
                        </DropdownMenuItem>
                    ))}
                </DropdownMenuGroup>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
