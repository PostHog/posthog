import { SearchIcon } from 'lucide-react'
import * as React from 'react'

import {
    cn,
    Combobox,
    ComboboxCollection,
    ComboboxContent,
    ComboboxEmpty,
    ComboboxGroup,
    ComboboxInput,
    ComboboxItem,
    ComboboxLabel,
    ComboboxList,
    ComboboxSeparator,
    ComboboxTrigger,
    InputGroupAddon,
    MenuEmpty,
} from '@posthog/quill-primitives'

export interface SwitcherMenuItem {
    value: string
    label: string
    icon?: React.ReactNode
    trailing?: React.ReactNode
    description?: React.ReactNode
    disabledReason?: string | null
    'data-attr'?: string
}

export interface SwitcherMenuGroup {
    label: string
    items: SwitcherMenuItem[]
}

export interface SwitcherMenuAction extends SwitcherMenuItem {
    onSelect: () => void
}

export interface SwitcherMenuProps {
    trigger: React.ReactElement
    groups: SwitcherMenuGroup[]
    actions?: SwitcherMenuAction[]
    value?: string | null
    onSelect: (value: string) => void
    searchPlaceholder?: string
    emptyText: string
    open?: boolean
    defaultOpen?: boolean
    onOpenChange?: (open: boolean) => void
    onSearchChange?: (search: string) => void
    contentClassName?: string
}

interface ListGroup {
    label: string | null
    values: string[]
}

export function SwitcherMenu({
    trigger,
    groups,
    actions = [],
    value = null,
    onSelect,
    searchPlaceholder = 'Search',
    emptyText,
    open,
    defaultOpen,
    onOpenChange,
    onSearchChange,
    contentClassName,
}: SwitcherMenuProps): React.ReactElement {
    const triggerRef = React.useRef<HTMLButtonElement>(null)
    const triggerId = React.useId()
    const searchRef = React.useRef<HTMLInputElement>(null)
    const [search, setSearch] = React.useState('')

    const query = onSearchChange ? '' : search.trim().toLowerCase()
    const shownGroups = groups
        .map((group) => ({
            ...group,
            items: query ? group.items.filter((item) => item.label.toLowerCase().includes(query)) : group.items,
        }))
        .filter((group) => group.items.length > 0)
    const listGroups: ListGroup[] = [
        ...shownGroups.map((group) => ({ label: group.label, values: group.items.map((item) => item.value) })),
        ...(actions.length > 0 ? [{ label: null, values: actions.map((action) => action.value) }] : []),
    ]
    const itemByValue = new Map<string, SwitcherMenuItem | SwitcherMenuAction>(
        [...shownGroups.flatMap((group) => group.items), ...actions].map((item) => [item.value, item])
    )
    const actionValues = new Set(actions.map((action) => action.value))

    return (
        <Combobox
            items={listGroups}
            // The menu filters above, so the actions always stay.
            filter={null}
            value={value}
            inputValue={search}
            open={open}
            defaultOpen={defaultOpen}
            autoHighlight
            highlightItemOnHover
            itemToStringLabel={(itemValue: string | null) =>
                itemValue ? (itemByValue.get(itemValue)?.label ?? '') : ''
            }
            onInputValueChange={(next: string) => {
                setSearch(next)
                onSearchChange?.(next)
            }}
            onOpenChange={(next: boolean) => {
                if (!next) {
                    setSearch('')
                    onSearchChange?.('')
                }
                onOpenChange?.(next)
            }}
            onValueChange={(next: string | null) => {
                if (next === null || next === value) {
                    return
                }
                const action = actions.find((candidate) => candidate.value === next)
                if (action) {
                    action.onSelect()
                } else {
                    onSelect(next)
                }
            }}
        >
            <ComboboxTrigger ref={triggerRef} id={triggerId} render={trigger} />
            {/* The trigger's label names the popup and the list, and the placeholder names the search. */}
            <ComboboxContent
                anchor={triggerRef}
                align="start"
                initialFocus={(openType: string) => (openType === 'touch' ? false : searchRef.current)}
                aria-labelledby={triggerId}
                className={cn('w-72', contentClassName)}
            >
                <ComboboxInput
                    ref={searchRef}
                    placeholder={searchPlaceholder}
                    aria-label={searchPlaceholder}
                    showTrigger={false}
                >
                    <InputGroupAddon align="inline-start">
                        <SearchIcon />
                    </InputGroupAddon>
                </ComboboxInput>
                {/* The actions never hide, so `ComboboxEmpty` never shows while there are any. This status row sits
                    outside the list, where a live region may go, and stays mounted, so a screen reader hears it fill.
                    Its margin matches the list's padding, so its text lines up with the rows below it. */}
                {actions.length > 0 && (
                    <MenuEmpty className="mx-1 w-auto empty:hidden">{shownGroups.length === 0 && emptyText}</MenuEmpty>
                )}
                <ComboboxList aria-labelledby={triggerId}>
                    {(group: ListGroup) => (
                        <ComboboxGroup key={group.label ?? 'actions'} items={group.values}>
                            {group.label !== null ? (
                                <ComboboxLabel>{group.label}</ComboboxLabel>
                            ) : (
                                shownGroups.length > 0 && <ComboboxSeparator />
                            )}
                            <ComboboxCollection>
                                {(itemValue: string) => {
                                    const item = itemByValue.get(itemValue)
                                    if (!item) {
                                        return null
                                    }
                                    return (
                                        <ComboboxItem
                                            key={itemValue}
                                            value={itemValue}
                                            action={actionValues.has(itemValue)}
                                            disabledReason={item.disabledReason}
                                            description={item.description}
                                            data-attr={item['data-attr']}
                                        >
                                            {item.icon}
                                            <span className="min-w-0 truncate">{item.label}</span>
                                            {item.trailing}
                                        </ComboboxItem>
                                    )
                                }}
                            </ComboboxCollection>
                        </ComboboxGroup>
                    )}
                </ComboboxList>
                {actions.length === 0 && <ComboboxEmpty>{emptyText}</ComboboxEmpty>}
            </ComboboxContent>
        </Combobox>
    )
}
