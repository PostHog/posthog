import { IconChevronDown, IconDownload } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSub,
    DropdownMenuSubContent,
    DropdownMenuSubTrigger,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { DataTableExportMenuItem } from './dataTableExportMenu'

/** The quill trigger and menu of the query table's export, with the same entries as the Lemon menu. */
export function QuillDataTableExportMenu({
    items,
    label,
    iconOnly,
    disabledReason,
}: {
    items: DataTableExportMenuItem[]
    label: string
    iconOnly: boolean
    disabledReason?: string
}): JSX.Element {
    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={
                    <Button
                        variant="outline"
                        size={iconOnly ? 'icon' : 'default'}
                        data-attr="data-table-export-menu"
                        disabledReason={disabledReason}
                        tooltip={iconOnly ? label : undefined}
                        aria-label={iconOnly ? label : undefined}
                    >
                        {iconOnly ? <IconDownload /> : label}
                        {iconOnly ? null : <IconChevronDown />}
                    </Button>
                }
            />
            <DropdownMenuContent align="end">
                {items.map((item) =>
                    item.items ? (
                        <DropdownMenuSub key={item.label}>
                            <DropdownMenuSubTrigger>{item.label}</DropdownMenuSubTrigger>
                            <DropdownMenuSubContent>
                                {item.items.map((subItem) => (
                                    <DropdownMenuItem
                                        key={subItem.label}
                                        onClick={subItem.onClick}
                                        data-attr={subItem['data-attr']}
                                    >
                                        {subItem.label}
                                    </DropdownMenuItem>
                                ))}
                            </DropdownMenuSubContent>
                        </DropdownMenuSub>
                    ) : (
                        <DropdownMenuItem key={item.label} onClick={item.onClick} data-attr={item['data-attr']}>
                            {item.label}
                        </DropdownMenuItem>
                    )
                )}
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
