import { useMemo } from 'react'

import { IconChat } from '@posthog/icons'
import { Button, Empty, EmptyHeader, EmptyMedia, EmptyTitle, Skeleton, Spinner, ThreadItemGroup } from '@posthog/quill'

import { IconArrowDown } from 'lib/lemon-ui/icons'

import type { MessageListProps } from '../Chat/MessageList'
import { isContinuation, messageItemContext, messageItemProps, orderTimeline } from '../Chat/messageTimeline'
import { useMessageListScroll } from '../Chat/useMessageListScroll'
import { QuillTicketMessage } from '../QuillTicketMessage/QuillTicketMessage'

type QuillTicketMessageListProps = Omit<MessageListProps, 'className' | 'minHeight' | 'maxHeight' | 'isCustomerView'>

/** A ticket's conversation as a Discussions-style feed. Fills its parent and scrolls on its own. */
export function QuillTicketMessageList({
    messages,
    messagesLoading,
    hasMoreMessages = false,
    olderMessagesLoading = false,
    onLoadOlderMessages,
    emptyMessage = 'No messages yet',
    extras,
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
}: QuillTicketMessageListProps): JSX.Element {
    const { containerRef, handleScroll, newContentBelow, jumpToLatest } = useMessageListScroll({
        lastMessageId: messages.length > 0 ? messages[messages.length - 1].id : null,
        messageCount: messages.length,
        extraCount: extras?.length ?? 0,
        hasMoreMessages,
        olderMessagesLoading,
        onLoadOlderMessages,
    })
    // Built once per change to the thread, so typing in the composer doesn't render every message again.
    const rows = useMemo(() => {
        const context = messageItemContext({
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
        const timeline = orderTimeline(messages, extras ?? [])
        return timeline.map((entry, index) =>
            entry.kind === 'extra' ? (
                // Agent reports and discussions keep their own look; the padding lines them up with messages.
                <div key={entry.extra.element.key ?? `extra-${index}`} className="px-2 py-1.5">
                    {entry.extra.element}
                </div>
            ) : (
                <QuillTicketMessage
                    key={`${entry.message.id}-${entry.message.version ?? 0}`}
                    isContinuation={isContinuation(timeline[index - 1], entry.message)}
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

    const renderBody = (): JSX.Element => {
        if (messagesLoading && messages.length === 0) {
            return (
                <div aria-busy aria-label="Loading messages" className="flex flex-col gap-3 p-3">
                    {Array.from({ length: 3 }, (_, index) => (
                        <Skeleton key={index} className="h-16" />
                    ))}
                </div>
            )
        }
        if (messages.length === 0) {
            return (
                <Empty className="flex-1">
                    <EmptyHeader>
                        <EmptyMedia variant="icon">
                            <IconChat />
                        </EmptyMedia>
                        <EmptyTitle>{emptyMessage}</EmptyTitle>
                    </EmptyHeader>
                </Empty>
            )
        }
        return <ThreadItemGroup>{rows}</ThreadItemGroup>
    }

    return (
        <div className="relative flex min-h-0 flex-1 flex-col">
            <div
                ref={containerRef}
                onScroll={handleScroll}
                data-attr="message-list-scroll"
                className="quill-scroll-fade min-h-0 flex-1 overflow-y-auto px-1"
            >
                {/* The fades stick inside the scroller's padding, so the space above and below the thread is
                    padding on this wrapper instead, which lets the fades sit on the scroller's edges. */}
                <div className="flex min-h-full flex-col py-3">
                    {olderMessagesLoading && (
                        <div className="flex justify-center py-2">
                            <Spinner />
                        </div>
                    )}
                    {renderBody()}
                </div>
            </div>
            {/* Over the bottom of the thread, not in the scroll flow, so it stays put while the reader is up in
                history. The strip ignores the pointer so only the button takes clicks. */}
            {newContentBelow && (
                <div className="pointer-events-none absolute inset-x-0 bottom-2 flex justify-center">
                    <Button variant="primary" className="pointer-events-auto shadow-md" onClick={jumpToLatest}>
                        <IconArrowDown />
                        See new messages
                    </Button>
                </div>
            )}
        </div>
    )
}
