import { useActions, useValues } from 'kea'
import { useLayoutEffect } from 'react'

import { Button, Text } from '@posthog/quill'

import { emojiSuggestionsLogic } from './emojiSuggestionsLogic'

/** When search finds nothing, asks for related emojis, as the Lemon picker's suggestions do. */
export function QuillEmojiPickerSuggestions({
    pickerKey,
    query,
    onEmojiSelect,
}: {
    pickerKey: string
    query: string
    onEmojiSelect: (emoji: string) => void
}): JSX.Element {
    const logic = emojiSuggestionsLogic({ pickerKey })
    const { isSearchable, loading, suggestions } = useValues(logic)
    const { setQuery } = useActions(logic)
    // Before paint, so the previous query's result never flashes. The cleanup cancels a pending debounce.
    useLayoutEffect(() => {
        setQuery(query)
        return () => setQuery('')
    }, [query, setQuery])

    if (isSearchable && loading) {
        return (
            <Text size="xs" variant="muted" render={<span />} className="quill-shimmer">
                Finding related emojis…
            </Text>
        )
    }
    if (!isSearchable || suggestions.length === 0) {
        return (
            <Text size="xs" variant="muted" render={<span />}>
                No emoji match “{query.trim()}”
            </Text>
        )
    }
    return (
        <span className="flex flex-col items-center gap-2">
            <Text size="xs" variant="muted" render={<span />}>
                No exact match. Related emojis:
            </Text>
            <span className="flex flex-wrap justify-center gap-0.5">
                {suggestions.map(({ emoji, label }) => (
                    <Button
                        key={emoji}
                        size="icon-lg"
                        aria-label={label}
                        tooltip={label}
                        className="text-xl"
                        onClick={() => onEmojiSelect(emoji)}
                        data-attr="emoji-picker-related-button"
                    >
                        {emoji}
                    </Button>
                ))}
            </span>
        </span>
    )
}
