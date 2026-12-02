import { useVirtualizer, type VirtualItem } from '@tanstack/react-virtual'
import { useActions, useMountedLogic, useValues } from 'kea'
import { useId, useMemo, useRef, useState } from 'react'

import { IconClock } from '@posthog/icons'
import {
    Autocomplete,
    AutocompleteEmpty,
    AutocompleteGroup,
    AutocompleteInput,
    AutocompleteItem,
    AutocompleteLabel,
    AutocompleteList,
    AutocompleteRow,
    Skeleton,
    Toolbar,
    ToolbarButton,
    cn,
} from '@posthog/quill'

import { EmojiEntry, EmojiGroup } from './emojiDataLogic'
import { EMOJI_GRID_COLUMNS, emojiGridLayout } from './emojiGridLayout'
import { emojiSuggestionsLogic } from './emojiSuggestionsLogic'
import { FREQUENT_GROUP_KEY, quillEmojiPickerLogic } from './quillEmojiPickerLogic'
import { QuillEmojiPickerSuggestions } from './QuillEmojiPickerSuggestions'
import { QuillEmojiPreview } from './QuillEmojiPreview'

const LABEL_ROW_HEIGHT = 28
const EMOJI_ROW_HEIGHT = 32
// Arrow keys move between rows that are mounted, so the rows next to the highlight must always be rendered.
const OVERSCAN_ROWS = 6

const CATEGORY_ICONS: Record<string, string> = {
    'smileys-emotion': '😀',
    'people-body': '👋',
    'animals-nature': '🐻',
    'food-drink': '🍔',
    'travel-places': '✈️',
    activities: '⚽',
    objects: '💡',
    symbols: '❤️',
    flags: '🏳️',
}

export interface QuillEmojiPickerPanelProps {
    onEmojiSelect: (emoji: string) => void
}

/**
 * The quill emoji picker: search, a grid of every emoji by category with arrow-key navigation, a row of
 * category shortcuts, and a preview of the highlighted emoji. Use it inside a Popover.
 */
export function QuillEmojiPickerPanel({ onEmojiSelect }: QuillEmojiPickerPanelProps): JSX.Element {
    const pickerKey = useId()
    const logic = quillEmojiPickerLogic({ pickerKey })
    const { visibleGroups, emojiGroupsLoading, search } = useValues(logic)
    const { setSearch, setHighlighted } = useActions(logic)
    // Mounted for the whole picker session, so related-emoji results stay cached while the user types.
    useMountedLogic(emojiSuggestionsLogic({ pickerKey }))
    const listRef = useRef<HTMLDivElement>(null)
    const [activeGroup, setActiveGroup] = useState<string | null>(null)

    const autocompleteItems = useMemo(
        () => visibleGroups.map((group) => ({ label: group.label, items: group.emojis })),
        [visibleGroups]
    )
    const layout = useMemo(() => emojiGridLayout(visibleGroups), [visibleGroups])
    const virtualizer = useVirtualizer({
        count: layout.rows.length,
        getScrollElement: () => listRef.current,
        estimateSize: (index) => (layout.rows[index].kind === 'label' ? LABEL_ROW_HEIGHT : EMOJI_ROW_HEIGHT),
        getItemKey: (index) => layout.rows[index].key,
        overscan: OVERSCAN_ROWS,
    })

    const searching = search.trim().length > 0
    const currentGroup = activeGroup ?? visibleGroups[0]?.key ?? null

    const scrollToGroup = (group: EmojiGroup): void => {
        const offset = virtualizer.getOffsetForIndex(layout.rowOfGroup[group.key], 'start')
        if (offset) {
            listRef.current?.scrollTo({ top: offset[0], behavior: 'smooth' })
            setActiveGroup(group.key)
        }
    }

    // The category of the topmost row in view is the one being read.
    const syncActiveGroup = (): void => {
        const topRow = virtualizer.getVirtualItemForOffset((listRef.current?.scrollTop ?? 0) + 8)
        setActiveGroup(topRow ? layout.rows[topRow.index].group.key : null)
    }

    const virtualRows = virtualizer.getVirtualItems()
    const rowsByGroup: { group: EmojiGroup; rows: VirtualItem[] }[] = []
    for (const virtualRow of virtualRows) {
        const group = layout.rows[virtualRow.index].group
        const last = rowsByGroup[rowsByGroup.length - 1]
        if (last?.group.key === group.key) {
            last.rows.push(virtualRow)
        } else {
            rowsByGroup.push({ group, rows: [virtualRow] })
        }
    }

    return (
        <div data-quill className="flex h-[26rem] w-[20.5rem] flex-col" data-attr="emoji-picker">
            <Autocomplete
                inline
                open
                grid
                virtualized
                // Wrapping would land on a row out of view, which isn't mounted, so the grid stops at its ends.
                loopFocus={false}
                filter={null}
                items={autocompleteItems}
                value={search}
                onValueChange={(value, details) => {
                    // Picking or arrowing to an emoji must not write its name into the search.
                    if (details.reason !== 'item-press' && details.reason !== 'list-navigation') {
                        setSearch(value)
                        setActiveGroup(null)
                        listRef.current?.scrollTo({ top: 0 })
                    }
                }}
                onItemHighlighted={(item, details) => {
                    setHighlighted((item as EmojiEntry | undefined) ?? null)
                    // The list doesn't scroll a virtualized highlight into view on its own.
                    if (item && details.reason === 'keyboard') {
                        virtualizer.scrollToIndex(layout.rowOfItem[details.index], { align: 'auto' })
                    }
                }}
                itemToStringValue={(item: EmojiEntry) => item.label}
            >
                <AutocompleteInput
                    autoFocus
                    placeholder="Search emoji"
                    aria-label="Search emoji"
                    showClear={searching}
                />
                {!searching && visibleGroups.length > 0 ? (
                    <Toolbar aria-label="Emoji categories" className="justify-between border-b border-border px-1 py-1">
                        {visibleGroups.map((group) => (
                            <ToolbarButton
                                key={group.key}
                                size="icon"
                                aria-label={group.label}
                                tooltip={group.label}
                                pressed={currentGroup === group.key}
                                onClick={() => scrollToGroup(group)}
                                className="text-base"
                            >
                                {group.key === FREQUENT_GROUP_KEY ? <IconClock /> : CATEGORY_ICONS[group.key]}
                            </ToolbarButton>
                        ))}
                    </Toolbar>
                ) : null}
                <AutocompleteList ref={listRef} onScroll={syncActiveGroup} className="max-h-none min-h-0 flex-1">
                    {emojiGroupsLoading && visibleGroups.length === 0 ? (
                        <div className="flex flex-col gap-1 p-1" role="status" aria-label="Loading emojis">
                            <Skeleton className="h-4 w-28" />
                            {[0, 1, 2, 3, 4].map((row) => (
                                <div key={row} className="flex gap-1">
                                    {Array.from({ length: EMOJI_GRID_COLUMNS }, (_, cell) => (
                                        <Skeleton key={cell} className="size-7 rounded-md" />
                                    ))}
                                </div>
                            ))}
                        </div>
                    ) : layout.rows.length > 0 ? (
                        // Spacers stand in for the rows out of view, so the scrollbar spans the whole catalog.
                        <div
                            // eslint-disable-next-line react/forbid-dom-props
                            style={{
                                paddingTop: virtualRows[0]?.start ?? 0,
                                paddingBottom:
                                    virtualizer.getTotalSize() - (virtualRows[virtualRows.length - 1]?.end ?? 0),
                            }}
                        >
                            {rowsByGroup.map(({ group, rows }) => (
                                <AutocompleteGroup key={group.key} items={group.emojis} className="pb-0">
                                    {rows.map((virtualRow) => {
                                        const row = layout.rows[virtualRow.index]
                                        return (
                                            <div
                                                key={virtualRow.key}
                                                data-index={virtualRow.index}
                                                ref={virtualizer.measureElement}
                                                className={cn(
                                                    'flow-root',
                                                    row.kind === 'label' && virtualRow.index > 0 && 'pt-1'
                                                )}
                                            >
                                                {row.kind === 'label' ? (
                                                    <AutocompleteLabel>{row.group.label}</AutocompleteLabel>
                                                ) : (
                                                    <AutocompleteRow>
                                                        {row.entries.map((entry, column) => (
                                                            <AutocompleteItem
                                                                key={entry.emoji}
                                                                index={row.firstItemIndex + column}
                                                                value={entry}
                                                                aria-label={entry.label}
                                                                title={entry.label}
                                                                render={<button type="button" />}
                                                                className="flex size-8 items-center justify-center rounded-md text-xl transition-transform duration-100 data-[highlighted]:scale-110 data-[highlighted]:bg-fill-hover data-[highlighted]:-outline-offset-2 motion-reduce:transition-none motion-reduce:data-[highlighted]:scale-100"
                                                                onClick={() => onEmojiSelect(entry.emoji)}
                                                                data-attr="emoji-picker-button"
                                                            >
                                                                {entry.emoji}
                                                            </AutocompleteItem>
                                                        ))}
                                                    </AutocompleteRow>
                                                )}
                                            </div>
                                        )
                                    })}
                                </AutocompleteGroup>
                            ))}
                        </div>
                    ) : null}
                </AutocompleteList>
                <AutocompleteEmpty className="flex flex-1 items-center justify-center p-4">
                    {searching && !emojiGroupsLoading ? (
                        <QuillEmojiPickerSuggestions
                            pickerKey={pickerKey}
                            query={search}
                            onEmojiSelect={onEmojiSelect}
                        />
                    ) : null}
                </AutocompleteEmpty>
                <QuillEmojiPreview pickerKey={pickerKey} />
            </Autocomplete>
        </div>
    )
}
