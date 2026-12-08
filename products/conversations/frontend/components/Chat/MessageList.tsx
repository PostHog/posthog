import { useMemo } from 'react'

import { LemonButton, Spinner } from '@posthog/lemon-ui'

import { IconArrowDown } from 'lib/lemon-ui/icons'

import type { AiFeedbackReasonEnumApi } from '../../generated/api.schemas'
import type { AITriageSource, AiReplyFeedbackRating, ChatMessage, MessageDeliveryStatus } from '../../types'
import { Message } from './Message'
import { type TimelineExtra, messageItemContext, messageItemProps, orderTimeline } from './messageTimeline'
import { useMessageListScroll } from './useMessageListScroll'

export interface MessageListProps {
    messages: ChatMessage[]
    messagesLoading: boolean
    hasMoreMessages?: boolean
    olderMessagesLoading?: boolean
    onLoadOlderMessages?: () => void
    emptyMessage?: string
    className?: string
    minHeight?: string
    maxHeight?: string
    /** When true, flips alignment so customer messages appear on the right (for customer-facing views) */
    isCustomerView?: boolean
    deliveryStatusByMessageId?: Map<string, MessageDeliveryStatus>
    /** ID of the latest AI message eligible for reviewer feedback */
    latestAiMessageId?: string | null
    latestAiDraftId?: string | null
    /** Recorded reviewer feedback keyed by message id */
    feedbackByMessageId?: Record<string, AiReplyFeedbackRating>
    /** Whether AI reply feedback controls are enabled */
    showAiReplyFeedback?: boolean
    aiReplyFeedbackDisabledReason?: string
    onSubmitAiReplyFeedback?: (
        messageId: string,
        rating: AiReplyFeedbackRating,
        feedbackText?: string,
        reasons?: AiFeedbackReasonEnumApi[]
    ) => void
    /** Non-message timeline entries, placed among the messages by their own timestamp. Opt-in, so a
     * customer-facing view never receives team-only content. */
    extras?: TimelineExtra[]
    currentUserId?: number | null
    /** False when the caller lacks ticket editor access (e.g. viewer-only). */
    canEditTicket?: boolean
    onEditMessage?: (message: ChatMessage) => void
    onDeleteMessage?: (messageId: string) => void
    fullEmailLoadingMessageId?: string | null
    onViewFullEmail?: (messageId: string) => void
    aiSources?: AITriageSource[]
    aiDraftApplying?: boolean
    onApplyAiDraft?: (message: ChatMessage) => void
}

const EMPTY_EXTRAS: TimelineExtra[] = []

export function MessageList({
    messages,
    messagesLoading,
    hasMoreMessages = false,
    olderMessagesLoading = false,
    onLoadOlderMessages,
    emptyMessage = 'No messages yet.',
    className = '',
    minHeight = '300px',
    maxHeight = '400px',
    isCustomerView,
    deliveryStatusByMessageId,
    latestAiMessageId,
    latestAiDraftId,
    feedbackByMessageId,
    showAiReplyFeedback,
    aiReplyFeedbackDisabledReason,
    onSubmitAiReplyFeedback,
    extras = EMPTY_EXTRAS,
    currentUserId,
    canEditTicket,
    onEditMessage,
    onDeleteMessage,
    fullEmailLoadingMessageId,
    onViewFullEmail,
    aiSources,
    aiDraftApplying,
    onApplyAiDraft,
}: MessageListProps): JSX.Element {
    const { containerRef, handleScroll, newContentBelow, jumpToLatest } = useMessageListScroll({
        lastMessageId: messages.length > 0 ? messages[messages.length - 1].id : null,
        messageCount: messages.length,
        extraCount: extras.length,
        hasMoreMessages,
        olderMessagesLoading,
        onLoadOlderMessages,
    })

    const timeline = useMemo(() => {
        const context = messageItemContext({
            isCustomerView,
            deliveryStatusByMessageId,
            latestAiMessageId,
            latestAiDraftId,
            feedbackByMessageId,
            showAiReplyFeedback,
            aiReplyFeedbackDisabledReason,
            onSubmitAiReplyFeedback,
            currentUserId,
            canEditTicket,
            onEditMessage,
            onDeleteMessage,
            fullEmailLoadingMessageId,
            onViewFullEmail,
            aiSources,
            aiDraftApplying,
            onApplyAiDraft,
        })
        return orderTimeline(messages, extras).map((entry) =>
            entry.kind === 'extra' ? (
                entry.extra.element
            ) : (
                <Message
                    key={`${entry.message.id}-${entry.message.version ?? 0}`}
                    {...messageItemProps(entry.message, context)}
                />
            )
        )
    }, [
        aiDraftApplying,
        aiReplyFeedbackDisabledReason,
        aiSources,
        canEditTicket,
        currentUserId,
        deliveryStatusByMessageId,
        extras,
        feedbackByMessageId,
        fullEmailLoadingMessageId,
        isCustomerView,
        latestAiDraftId,
        latestAiMessageId,
        messages,
        onApplyAiDraft,
        onDeleteMessage,
        onEditMessage,
        onSubmitAiReplyFeedback,
        onViewFullEmail,
        showAiReplyFeedback,
    ])

    return (
        // The wrapper is the component root, so it keeps the contract the scroll container used to
        // hold: it takes the caller's className and the height bounds, and stays the flex child
        // callers lay out against. Without that, a caller's spacing (e.g. `mb-3`) would land inside
        // the wrapper and stop separating the thread from whatever follows it.
        <div className={`relative flex flex-col flex-1 min-h-0 ${className}`} style={{ minHeight, maxHeight }}>
            <div
                ref={containerRef}
                onScroll={handleScroll}
                data-attr="message-list-scroll"
                className="flex-1 min-h-0 overflow-y-auto space-y-1.5"
            >
                {olderMessagesLoading && (
                    <div className="flex items-center justify-center py-2">
                        <Spinner className="text-sm" />
                    </div>
                )}
                {messagesLoading && messages.length === 0 ? (
                    <div className="flex items-center justify-center h-full">
                        <Spinner />
                    </div>
                ) : messages.length === 0 ? (
                    <div className="flex items-center justify-center h-full text-muted-alt text-sm">{emptyMessage}</div>
                ) : (
                    <>{timeline}</>
                )}
            </div>
            {/* Sits over the bottom of the thread, not in the scroll flow, so it stays put as a
                jump-to-latest affordance while the reader is up in history. The strip ignores
                pointer events so only the pill itself is clickable. */}
            {newContentBelow && (
                <div className="absolute inset-x-0 bottom-2 flex justify-center pointer-events-none">
                    <LemonButton
                        type="primary"
                        size="small"
                        icon={<IconArrowDown />}
                        onClick={jumpToLatest}
                        className="pointer-events-auto rounded-full shadow-md"
                    >
                        See new messages
                    </LemonButton>
                </div>
            )}
        </div>
    )
}
