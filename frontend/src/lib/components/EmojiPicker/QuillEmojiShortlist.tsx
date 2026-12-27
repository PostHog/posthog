import { useValues } from 'kea'
import { forwardRef, useImperativeHandle, useMemo, useState } from 'react'

import { ItemMenuItem, Popover, PopoverContent } from '@posthog/quill'

import { emojiUsageLogic } from 'lib/lemon-ui/LemonTextArea/emojiUsageLogic'

import { emojiDataLogic } from './emojiDataLogic'
import { EmojiShortlistMatch, rankEmojiShortlist } from './emojiSearch'

/** Slack shows nothing for a single character, so `:)` and `:D` stay plain text. */
const EMOJI_SHORTLIST_MIN_QUERY = 2

export interface QuillEmojiShortlistRef {
    /** The editor forwards its keys here while the list is open. Returns true when the list used the key. */
    onKeyDown: (event: KeyboardEvent) => boolean
}

export interface QuillEmojiShortlistProps {
    query: string
    anchor: HTMLElement | null
    onSelect: (emoji: string) => void
    onClose: () => void
}

function Shortcode({ match }: { match: EmojiShortlistMatch }): JSX.Element {
    const { shortcode } = match.entry
    if (match.matchStart < 0) {
        return <span className="text-muted-foreground">:{shortcode}:</span>
    }
    const end = match.matchStart + match.matchLength
    return (
        <span className="text-muted-foreground">
            :{shortcode.slice(0, match.matchStart)}
            <span className="font-semibold text-foreground">{shortcode.slice(match.matchStart, end)}</span>
            {shortcode.slice(end)}:
        </span>
    )
}

/**
 * The `:` emoji type-ahead on quill: a short list of the best matches above the caret. Focus stays in
 * the editor, so typing keeps narrowing the list. Arrow keys move, Enter or Tab picks, Escape closes.
 */
export const QuillEmojiShortlist = forwardRef<QuillEmojiShortlistRef, QuillEmojiShortlistProps>(
    function QuillEmojiShortlist({ query, anchor, onSelect, onClose }, ref) {
        const { emojiGroups } = useValues(emojiDataLogic)
        const { emojiUsageCounts } = useValues(emojiUsageLogic)
        const [active, setActive] = useState({ query, index: 0 })
        const activeIndex = active.query === query ? active.index : 0

        const matches = useMemo(() => {
            if (!emojiGroups || query.length < EMOJI_SHORTLIST_MIN_QUERY) {
                return []
            }
            return rankEmojiShortlist(emojiGroups, query, emojiUsageCounts)
        }, [emojiGroups, emojiUsageCounts, query])
        const open = matches.length > 0

        useImperativeHandle(
            ref,
            () => ({
                onKeyDown: (event) => {
                    if (!open) {
                        return false
                    }
                    if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
                        const step = event.key === 'ArrowDown' ? 1 : -1
                        setActive({ query, index: (activeIndex + step + matches.length) % matches.length })
                        return true
                    }
                    if (event.key === 'Enter' || event.key === 'Tab') {
                        onSelect(matches[activeIndex].entry.emoji)
                        return true
                    }
                    return false
                },
            }),
            [open, matches, activeIndex, query, onSelect]
        )

        return (
            <Popover
                open={open}
                onOpenChange={(next) => {
                    if (!next) {
                        onClose()
                    }
                }}
            >
                <PopoverContent
                    anchor={anchor}
                    side="top"
                    align="start"
                    initialFocus={false}
                    finalFocus={false}
                    role="listbox"
                    aria-label="Emoji suggestions"
                    className="min-w-72 gap-0 p-1"
                    data-attr="emoji-shortlist"
                >
                    {matches.map((match, index) => (
                        <ItemMenuItem
                            key={match.entry.emoji}
                            role="option"
                            aria-selected={index === activeIndex}
                            data-highlighted={index === activeIndex ? '' : undefined}
                            tabIndex={-1}
                            // Keeps focus, and the caret, in the editor.
                            onMouseDown={(event) => event.preventDefault()}
                            onMouseEnter={() => setActive({ query, index })}
                            onClick={() => onSelect(match.entry.emoji)}
                            className="gap-2"
                            data-attr="emoji-shortlist-item"
                        >
                            <span className="text-lg leading-none">{match.entry.emoji}</span>
                            <span className="truncate">
                                <Shortcode match={match} />
                            </span>
                        </ItemMenuItem>
                    ))}
                </PopoverContent>
            </Popover>
        )
    }
)
