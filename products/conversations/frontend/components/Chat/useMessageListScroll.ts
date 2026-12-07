import { useEffect, useRef, useState } from 'react'

interface MessageListScrollOptions {
    /** The newest message's id, which tells a tail append from an older page prepended above. */
    lastMessageId: string | null
    messageCount: number
    extraCount: number
    hasMoreMessages: boolean
    olderMessagesLoading: boolean
    onLoadOlderMessages?: () => void
}

interface MessageListScroll {
    containerRef: React.RefObject<HTMLDivElement>
    handleScroll: () => void
    newContentBelow: boolean
    jumpToLatest: () => void
}

export function useMessageListScroll({
    lastMessageId,
    messageCount,
    extraCount,
    hasMoreMessages,
    olderMessagesLoading,
    onLoadOlderMessages,
}: MessageListScrollOptions): MessageListScroll {
    const containerRef = useRef<HTMLDivElement>(null)
    // Whether the reader is at (or near) the bottom of the thread. Starts true so
    // the thread opens on its latest message; scrolling up clears it and scrolling
    // back down restores it. Auto-scroll is gated on this so late-arriving content
    // — notably a self-driving agent report, which loads on its own async request
    // separate from the polled messages — never yanks a reader who has scrolled up
    // into history back down to the bottom.
    const pinnedToBottomRef = useRef(true)
    // Latches once the thread has been opened at the bottom, so that initial jump
    // happens exactly once per loaded thread rather than on every content change.
    const openedAtBottomRef = useRef(false)
    // Raised when new tail content lands while the reader has scrolled up into
    // history. Drives the "See new messages" pill so they can drop to the latest
    // on their own terms instead of being yanked down.
    const [newContentBelow, setNewContentBelow] = useState(false)
    // The previous newest message id, so the effect can tell a real tail append (or a new
    // agent report) from an older-page prepend — "Load older" grows messageCount
    // too, but must never raise the pill.
    const prevLastMessageIdRef = useRef<string | null>(null)
    const prevExtrasCountRef = useRef(0)

    const scrollToBottom = (behavior: ScrollBehavior = 'smooth'): void => {
        const container = containerRef.current
        if (container) {
            container.scrollTo({ top: container.scrollHeight, behavior })
        }
    }

    const jumpToLatest = (): void => {
        pinnedToBottomRef.current = true
        setNewContentBelow(false)
        scrollToBottom()
    }

    useEffect(() => {
        // No content yet: reset the latch and tail tracking so a freshly loaded
        // thread opens at the bottom again (e.g. after switching tickets).
        if (messageCount === 0 && extraCount === 0) {
            openedAtBottomRef.current = false
            prevLastMessageIdRef.current = null
            prevExtrasCountRef.current = 0
            setNewContentBelow(false)
            return
        }

        const prevLastMessageId = prevLastMessageIdRef.current
        const prevExtrasCount = prevExtrasCountRef.current
        prevLastMessageIdRef.current = lastMessageId
        prevExtrasCountRef.current = extraCount

        // Open at the latest message the first time content lands, instantly.
        if (!openedAtBottomRef.current) {
            openedAtBottomRef.current = true
            pinnedToBottomRef.current = true
            scrollToBottom('instant')
            return
        }

        // Only a tail append (newest message id advanced) or a new extra (agent
        // report) counts as new content below. Prepending older pages changes
        // messages[0], not the last id, so "Load older" never raises the pill.
        const tailGrew = lastMessageId !== prevLastMessageId || extraCount > prevExtrasCount
        if (!tailGrew) {
            return
        }

        // Follow the tail when the reader is already there; otherwise hold their
        // position and raise the pill so they can drop to the latest themselves.
        if (pinnedToBottomRef.current) {
            scrollToBottom()
        } else {
            setNewContentBelow(true)
        }
    }, [lastMessageId, extraCount, messageCount])

    const handleScroll = (): void => {
        const container = containerRef.current
        if (!container) {
            return
        }

        // Track whether the reader is pinned to the bottom. The window is generous
        // so a smooth auto-scroll still in flight keeps counting as pinned.
        pinnedToBottomRef.current = container.scrollHeight - container.scrollTop - container.clientHeight < 120
        // Returning to the bottom (by the pill or by hand) clears the pill.
        if (pinnedToBottomRef.current) {
            setNewContentBelow(false)
        }

        if (olderMessagesLoading || !hasMoreMessages || !onLoadOlderMessages) {
            return
        }

        if (container.scrollTop < 50) {
            onLoadOlderMessages()
        }
    }

    return { containerRef, handleScroll, newContentBelow, jumpToLatest }
}
