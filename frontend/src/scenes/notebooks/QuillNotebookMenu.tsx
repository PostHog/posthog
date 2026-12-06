import { Fragment } from 'react'

import { IconEllipsis } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from '@posthog/quill'

import type { NotebookMenuItem } from './useNotebookMenuItems'

export function QuillNotebookMenu({ items }: { items: NotebookMenuItem[] }): JSX.Element {
    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={<Button size="icon" aria-label="Notebook options" tooltip="Notebook options" data-quill />}
            >
                <IconEllipsis />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end" className="min-w-48">
                <DropdownMenuGroup>
                    {items.map((item) => (
                        <Fragment key={item.key}>
                            {item.danger && <DropdownMenuSeparator />}
                            <DropdownMenuItem
                                onClick={item.onClick}
                                data-attr={item.dataAttr}
                                variant={item.danger ? 'destructive' : undefined}
                                disabledReason={item.disabledReason}
                            >
                                {item.icon}
                                {item.label}
                            </DropdownMenuItem>
                        </Fragment>
                    ))}
                </DropdownMenuGroup>
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
