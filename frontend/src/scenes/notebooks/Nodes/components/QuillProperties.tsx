import { IconPin, IconPinFilled, IconSearch } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuCheckboxItem,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    FilterMenuTrigger,
    FilterRadioSubMenu,
    InputGroup,
    InputGroupAddon,
    InputGroupInput,
    Text,
} from '@posthog/quill'

import { PropertiesTable } from 'lib/components/PropertiesTable'
import { PropertyKeyInfo } from 'lib/components/PropertyKeyInfo'

import type { PropertiesProps } from './Properties'
import type { PropertiesFilterState } from './usePropertiesFilter'

const SHOW_OPTIONS = [
    { value: 'pinned', label: 'Pinned properties' },
    { value: 'all', label: 'All properties' },
] as const

export function QuillProperties({
    pinnedProperties,
    onPin,
    onUnpin,
    type,
    filter,
}: PropertiesProps & { filter: PropertiesFilterState }): JSX.Element {
    const {
        searchTerm,
        setSearchTerm,
        showPinnedOnly,
        setShowPinnedOnly,
        hideNullValues,
        setHideNullValues,
        filteredProperties,
        numProperties,
        totalProperties,
        emptyMessage,
        isFiltered,
    } = filter

    return (
        <div data-quill className="flex flex-col gap-2 px-4 py-2">
            <div className="flex items-center gap-2">
                <InputGroup size="sm" className="flex-1">
                    <InputGroupAddon align="inline-start">
                        <IconSearch />
                    </InputGroupAddon>
                    <InputGroupInput
                        type="search"
                        placeholder="Search properties…"
                        aria-label="Search properties"
                        value={searchTerm}
                        onChange={(event) => setSearchTerm(event.target.value)}
                    />
                </InputGroup>
                <DropdownMenu>
                    <FilterMenuTrigger active={!showPinnedOnly} />
                    <DropdownMenuContent align="end">
                        <FilterRadioSubMenu
                            label="Show"
                            options={SHOW_OPTIONS}
                            value={showPinnedOnly ? 'pinned' : 'all'}
                            defaultValue="pinned"
                            onChange={(value) => setShowPinnedOnly(value === 'pinned')}
                        />
                        <DropdownMenuSeparator />
                        <DropdownMenuCheckboxItem
                            checked={!hideNullValues}
                            onCheckedChange={(checked) => setHideNullValues(!checked)}
                        >
                            Show null values
                        </DropdownMenuCheckboxItem>
                        {!showPinnedOnly ? (
                            <>
                                <DropdownMenuSeparator />
                                <DropdownMenuItem variant="destructive" onClick={() => setShowPinnedOnly(true)}>
                                    Clear filters
                                </DropdownMenuItem>
                            </>
                        ) : null}
                    </DropdownMenuContent>
                </DropdownMenu>
            </div>

            {numProperties === 0 ? (
                <Text size="xs" variant="muted" className="m-0 py-2 text-center">
                    {emptyMessage}
                </Text>
            ) : (
                <div className="flex flex-col">
                    {Object.entries(filteredProperties).map(([key, value], index) => {
                        const isPinned = pinnedProperties.includes(key)
                        const pinLabel = isPinned ? 'Unpin property' : 'Pin property'
                        const isLast = index === numProperties - 1

                        return (
                            <div key={key} className={isLast ? 'py-1' : 'border-b border-border py-1'}>
                                <div className="flex items-center justify-between gap-2">
                                    <PropertyKeyInfo value={key} />
                                    <Button
                                        size="icon-xs"
                                        aria-label={pinLabel}
                                        tooltip={pinLabel}
                                        onClick={isPinned ? () => onUnpin(key) : () => onPin(key)}
                                    >
                                        {isPinned ? <IconPinFilled /> : <IconPin />}
                                    </Button>
                                </div>
                                <PropertiesTable
                                    properties={value}
                                    rootKey={key}
                                    type={type}
                                    embedded
                                    sortProperties={false}
                                    collapsible
                                />
                            </div>
                        )
                    })}
                </div>
            )}

            {isFiltered && numProperties > 0 ? (
                <Text size="xs" variant="muted" className="m-0">
                    Showing {numProperties} of {totalProperties} properties
                </Text>
            ) : null}
        </div>
    )
}
