import { Fragment, useState } from 'react'

import { IconEllipsis } from '@posthog/icons'
import { Button, Popover, PopoverContent, PopoverTrigger, Separator } from '@posthog/quill'

import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { TaxonomicPopover } from 'lib/components/TaxonomicPopover/TaxonomicPopover'

import { DataTableColumnMenu } from '~/queries/nodes/DataTable/buildDataTableColumnMenu'
import { AnyDataNode } from '~/queries/schema/schema-general'

/** The quill table's column header menu: the same entries as the Lemon menu, behind a "…" button beside the title. */
export function QuillDataTableColumnMenu({
    menu,
    groupTypes,
    metadataSource,
}: {
    menu: DataTableColumnMenu
    groupTypes: TaxonomicFilterGroupType[]
    metadataSource: AnyDataNode
}): JSX.Element {
    const [open, setOpen] = useState(false)

    return (
        <Popover open={open} onOpenChange={setOpen}>
            <PopoverTrigger
                render={
                    <Button
                        size="icon-xs"
                        aria-label={`Actions for the ${menu.title} column`}
                        tooltip={`Actions for the ${menu.title} column`}
                        data-attr="table-header-more"
                        className="opacity-60 hover:opacity-100 data-[popup-open]:opacity-100"
                    >
                        <IconEllipsis />
                    </Button>
                }
            />
            <PopoverContent align="start" role="menu" className="w-64 gap-px p-1">
                <div className="flex min-w-0 flex-col px-2 py-1">
                    <span className="truncate font-mono text-xs font-semibold">{menu.title}</span>
                    {menu.expression !== undefined ? (
                        <span className="truncate font-mono text-xs text-muted-foreground">{menu.expression}</span>
                    ) : null}
                </div>
                {menu.groups.map((group, groupIndex) => (
                    <Fragment key={groupIndex}>
                        <Separator className="my-1" />
                        {group.map((item) =>
                            item.kind === 'action' ? (
                                // The same row a quill menu item renders. A menu cannot host the pickers' popovers.
                                <Button
                                    key={item.label}
                                    size="row"
                                    left
                                    role="menuitem"
                                    variant={item.danger ? 'destructive' : 'default'}
                                    data-attr={item.dataAttr}
                                    onClick={() => {
                                        setOpen(false)
                                        item.onClick()
                                    }}
                                >
                                    {item.label}
                                </Button>
                            ) : (
                                <TaxonomicPopover
                                    key={item.label}
                                    groupType={groupTypes[0]}
                                    value={item.value}
                                    groupTypes={groupTypes}
                                    metadataSource={metadataSource}
                                    renderValue={item.value ? () => <>{item.label}</> : undefined}
                                    placeholder={item.value ? undefined : item.label}
                                    data-attr={item.dataAttr}
                                    type="tertiary"
                                    fullWidth
                                    className="font-normal"
                                    selectingKeyOnly={item.selectingKeyOnly}
                                    onChange={(value, groupType) => {
                                        setOpen(false)
                                        item.onChange(value, groupType)
                                    }}
                                />
                            )
                        )}
                    </Fragment>
                ))}
            </PopoverContent>
        </Popover>
    )
}
