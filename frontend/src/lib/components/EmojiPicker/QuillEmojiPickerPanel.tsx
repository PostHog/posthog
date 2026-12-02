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
    Text,
    Toolbar,
    ToolbarButton,
} from '@posthog/quill'

import { EmojiEntry, EmojiGroup } from './emojiDataLogic'
import { emojiSuggestionsLogic } from './emojiSuggestionsLogic'
import { FREQUENT_GROUP_KEY, quillEmojiPickerLogic } from './quillEmojiPickerLogic'
import { QuillEmojiPickerSuggestions } from './QuillEmojiPickerSuggestions'

const COLUMNS = 9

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

function chunk<T>(items: readonly T[], size: number): T[][] {
    const rows: T[][] = []
    for (let i = 0; i < items.length; i += size) {
        rows.push(items.slice(i, i + size))
    }
    return rows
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

    const groupLabelId = (group: EmojiGroup): string => `${pickerKey}-${group.key}`
    const searching = search.trim().length > 0
    const currentGroup = activeGroup ?? visibleGroups[0]?.key ?? null

    const scrollToGroup = (group: EmojiGroup): void => {
        const list = listRef.current
        const label = document.getElementById(groupLabelId(group))
        if (list && label) {
            list.scrollTo({ top: label.offsetTop - list.offsetTop, behavior: 'smooth' })
            setActiveGroup(group.key)
        }
    }

    // The category whose label has scrolled past the top of the list is the one being read.
    const syncActiveGroup = (): void => {
        const list = listRef.current
        if (!list) {
            return
        }
        let current: string | null = null
        for (const group of visibleGroups) {
            const label = document.getElementById(groupLabelId(group))
            if (label && label.offsetTop - list.offsetTop <= list.scrollTop + 8) {
                current = group.key
            }
        }
        setActiveGroup(current)
    }

    return (
        <div data-quill className="flex h-[26rem] w-[20.5rem] flex-col" data-attr="emoji-picker">
            <Autocomplete
                inline
                open
                grid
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
                onItemHighlighted={(item) => setHighlighted((item as EmojiEntry | undefined) ?? null)}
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
                                    {Array.from({ length: COLUMNS }, (_, cell) => (
                                        <Skeleton key={cell} className="size-7 rounded-md" />
                                    ))}
                                </div>
                            ))}
                        </div>
                    ) : (
                        visibleGroups.map((group) => (
                            <AutocompleteGroup key={group.key} items={group.emojis}>
                                <AutocompleteLabel id={groupLabelId(group)}>{group.label}</AutocompleteLabel>
                                {chunk(group.emojis, COLUMNS).map((row, rowIndex) => (
                                    <AutocompleteRow key={rowIndex}>
                                        {row.map((entry) => (
                                            <AutocompleteItem
                                                key={entry.emoji}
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
                                ))}
                            </AutocompleteGroup>
                        ))
                    )}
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

/** Its own component, so moving the highlight renders only this strip and not the whole grid. */
function QuillEmojiPreview({ pickerKey }: { pickerKey: string }): JSX.Element {
    const { highlighted } = useValues(quillEmojiPickerLogic({ pickerKey }))

    return (
        <div className="flex h-12 shrink-0 items-center gap-2 border-t border-border px-3" aria-hidden>
            {highlighted ? (
                <>
                    <span className="text-3xl leading-none">{highlighted.emoji}</span>
                    <Text size="xs" weight="medium" render={<span />} className="truncate">
                        {highlighted.label}
                    </Text>
                </>
            ) : (
                <Text size="xs" variant="muted" render={<span />}>
                    Use the arrow keys to browse, Enter to pick
                </Text>
            )}
        </div>
    )
}
