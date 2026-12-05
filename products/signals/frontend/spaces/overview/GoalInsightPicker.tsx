import { useCallback, useMemo, useRef, useState } from 'react'

import { IconGraph, IconX } from '@posthog/icons'
import {
    Button,
    Combobox,
    ComboboxContent,
    ComboboxInput,
    ComboboxItem,
    ComboboxList,
    ComboboxSeparator,
    ComboboxTrigger,
    MenuLabel,
    Spinner,
} from '@posthog/quill'

import type { GoalInsightOption } from './spaceOverviewLogic'

const NO_INSIGHT_KEY = '__no_insight__'

export interface GoalInsightPickerProps {
    id: string
    selectedShortId: string | null
    selectedName: string | null
    options: GoalInsightOption[]
    loading: boolean
    unavailable: boolean
    forbidden?: boolean
    search: string
    disabledReason?: string
    invalid?: boolean
    onSearchChange: (search: string) => void
    onSelect: (shortId: string | null, name: string | null) => void
}

export function GoalInsightPicker({
    id,
    selectedShortId,
    selectedName,
    options,
    loading,
    unavailable,
    forbidden = false,
    search,
    disabledReason,
    invalid,
    onSearchChange,
    onSelect,
}: GoalInsightPickerProps): JSX.Element {
    const [open, setOpen] = useState(false)
    const triggerRef = useRef<HTMLButtonElement>(null)

    const { namesByShortId, items, selectableOptions } = useMemo(() => {
        const activeOptions = loading || unavailable ? [] : options
        const map = new Map<string, string>()
        if (selectedShortId) {
            map.set(selectedShortId, selectedName || selectedShortId)
        }
        for (const option of activeOptions) {
            map.set(option.shortId, option.name)
        }
        const keys: string[] = []
        if (!loading && !unavailable && (selectedShortId !== null || search.trim() === '')) {
            keys.push(NO_INSIGHT_KEY)
        }
        for (const option of activeOptions) {
            keys.push(option.shortId)
        }
        return { namesByShortId: map, items: keys, selectableOptions: activeOptions }
    }, [loading, options, search, selectedName, selectedShortId, unavailable])

    const itemToStringLabel = useCallback(
        (key: string): string => (key === NO_INSIGHT_KEY ? 'No insight' : (namesByShortId.get(key) ?? key)),
        [namesByShortId]
    )

    const handleValueChange = useCallback(
        (next: string | null): void => {
            if (!next || next === NO_INSIGHT_KEY) {
                onSelect(null, null)
            } else {
                onSelect(next, namesByShortId.get(next) ?? next)
            }
            setOpen(false)
        },
        [namesByShortId, onSelect]
    )

    const resolvedDisplayName = selectedShortId
        ? (selectedName ?? namesByShortId.get(selectedShortId) ?? selectedShortId)
        : null

    return (
        <div className="flex min-w-0 items-center gap-2">
            <Combobox<string>
                items={items}
                filter={null}
                open={open}
                onOpenChange={setOpen}
                value={selectedShortId ?? NO_INSIGHT_KEY}
                onValueChange={handleValueChange}
                inputValue={search}
                onInputValueChange={onSearchChange}
                itemToStringLabel={itemToStringLabel}
            >
                <ComboboxTrigger
                    ref={triggerRef}
                    render={
                        <Button
                            id={id}
                            type="button"
                            variant="outline"
                            disabledReason={disabledReason}
                            aria-invalid={invalid || undefined}
                            className="min-w-0 flex-1 justify-between"
                            data-attr="inbox-space-goal-insight-trigger"
                        />
                    }
                >
                    <span className="flex min-w-0 items-center gap-2 truncate">
                        <IconGraph className="size-4 shrink-0 text-muted-foreground" aria-hidden />
                        <span className={resolvedDisplayName ? 'truncate' : 'truncate text-muted-foreground'}>
                            {resolvedDisplayName ?? 'No insight'}
                        </span>
                    </span>
                </ComboboxTrigger>
                <ComboboxContent anchor={triggerRef} className="w-80 max-w-[calc(100vw-2rem)]">
                    <ComboboxInput
                        placeholder="Search saved insights…"
                        showTrigger={false}
                        data-attr="inbox-space-goal-insight-search"
                    />
                    {loading && (
                        <MenuLabel>
                            <span className="flex items-center gap-2">
                                <Spinner />
                                Loading saved insights…
                            </span>
                        </MenuLabel>
                    )}
                    {!loading && unavailable && (
                        <MenuLabel className="whitespace-normal">
                            {forbidden
                                ? 'You don’t have access to view saved insights.'
                                : 'Couldn’t load saved insights. Close and try searching again.'}
                        </MenuLabel>
                    )}
                    {!loading && !unavailable && selectableOptions.length === 0 && (
                        <MenuLabel className="whitespace-normal">
                            {search.trim() ? 'No saved insights match your search.' : 'No saved insights found.'}
                        </MenuLabel>
                    )}
                    <ComboboxList>
                        {(key: string) =>
                            key === NO_INSIGHT_KEY ? (
                                <div key={key}>
                                    <ComboboxItem value={key} data-attr="inbox-space-goal-insight-none">
                                        No insight
                                    </ComboboxItem>
                                    {selectableOptions.length > 0 && <ComboboxSeparator />}
                                </div>
                            ) : (
                                <ComboboxItem
                                    key={key}
                                    value={key}
                                    description={key}
                                    data-attr="inbox-space-goal-insight-option"
                                >
                                    <span className="truncate">{namesByShortId.get(key) ?? key}</span>
                                </ComboboxItem>
                            )
                        }
                    </ComboboxList>
                </ComboboxContent>
            </Combobox>

            {selectedShortId && (
                <Button
                    type="button"
                    size="icon"
                    variant="outline"
                    disabledReason={disabledReason}
                    aria-label="Remove insight"
                    tooltip="Remove insight"
                    onClick={() => onSelect(null, null)}
                    data-attr="inbox-space-goal-insight-clear"
                >
                    <IconX />
                </Button>
            )}
        </div>
    )
}
