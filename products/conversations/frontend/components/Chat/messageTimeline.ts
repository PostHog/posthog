import { isThreadItemContinuation } from '@posthog/quill'

import type { AiFeedbackReasonEnumApi } from '../../generated/api.schemas'
import type { AITriageSource, AiReplyFeedbackRating, ChatMessage, MessageDeliveryStatus } from '../../types'
import type { MessageProps } from './Message'

/** A non-message entry in the thread, e.g. an agent's findings. `at` is what orders it among the
 * messages; `element` carries its own React key. */
export interface TimelineExtra {
    at: string
    element: JSX.Element
}

export interface MessageItemContext {
    isCustomerView: boolean
    deliveryStatusByMessageId: Map<string, MessageDeliveryStatus>
    latestAiMessageId: string | null
    latestAiDraftId: string | null
    feedbackByMessageId: Record<string, AiReplyFeedbackRating>
    showAiReplyFeedback: boolean
    aiReplyFeedbackDisabledReason?: string
    onSubmitAiReplyFeedback?: (
        messageId: string,
        rating: AiReplyFeedbackRating,
        feedbackText?: string,
        reasons?: AiFeedbackReasonEnumApi[]
    ) => void
    currentUserId: number | null
    canEditTicket: boolean
    onEditMessage?: (message: ChatMessage) => void
    onDeleteMessage?: (messageId: string) => void
    fullEmailLoadingMessageId: string | null
    onViewFullEmail?: (messageId: string) => void
    aiSources: AITriageSource[]
    aiDraftApplying: boolean
    onApplyAiDraft?: (message: ChatMessage) => void
}

const EMPTY_DELIVERY_STATUS_BY_MESSAGE_ID = new Map<string, MessageDeliveryStatus>()
const EMPTY_FEEDBACK_BY_MESSAGE_ID: Record<string, AiReplyFeedbackRating> = {}
const EMPTY_AI_SOURCES: AITriageSource[] = []

/** Fills in what a thread's caller left out. The empty collections are module constants, so memoized rows stay stable. */
export function messageItemContext(options: Partial<MessageItemContext>): MessageItemContext {
    return {
        ...options,
        isCustomerView: options.isCustomerView ?? false,
        deliveryStatusByMessageId: options.deliveryStatusByMessageId ?? EMPTY_DELIVERY_STATUS_BY_MESSAGE_ID,
        latestAiMessageId: options.latestAiMessageId ?? null,
        latestAiDraftId: options.latestAiDraftId ?? null,
        feedbackByMessageId: options.feedbackByMessageId ?? EMPTY_FEEDBACK_BY_MESSAGE_ID,
        showAiReplyFeedback: options.showAiReplyFeedback ?? false,
        currentUserId: options.currentUserId ?? null,
        canEditTicket: options.canEditTicket ?? false,
        fullEmailLoadingMessageId: options.fullEmailLoadingMessageId ?? null,
        aiSources: options.aiSources ?? EMPTY_AI_SOURCES,
        aiDraftApplying: options.aiDraftApplying ?? false,
    }
}

export function messageItemProps(message: ChatMessage, context: MessageItemContext): MessageProps {
    const isCustomer = message.authorType === 'customer'
    const canModify =
        context.canEditTicket &&
        !!message.isPrivate &&
        message.authorType === 'human' &&
        !!context.currentUserId &&
        message.createdBy?.id === context.currentUserId
    const { onSubmitAiReplyFeedback, onEditMessage, onDeleteMessage, onViewFullEmail, onApplyAiDraft } = context

    return {
        message,
        isCustomer: context.isCustomerView ? !isCustomer : isCustomer,
        deliveryStatus: context.deliveryStatusByMessageId.get(message.id),
        showAiReplyFeedback:
            context.showAiReplyFeedback && message.id === context.latestAiMessageId && message.authorType === 'AI',
        aiReplyFeedbackRating: context.feedbackByMessageId[message.id] ?? null,
        aiReplyFeedbackDisabledReason: context.aiReplyFeedbackDisabledReason,
        onSubmitAiReplyFeedback: onSubmitAiReplyFeedback
            ? (rating, feedbackText, reasons) => onSubmitAiReplyFeedback(message.id, rating, feedbackText, reasons)
            : undefined,
        onEdit: canModify && onEditMessage ? () => onEditMessage(message) : undefined,
        onDelete: canModify && onDeleteMessage ? () => onDeleteMessage(message.id) : undefined,
        fullEmailLoading: context.fullEmailLoadingMessageId === message.id,
        onViewFullEmail: onViewFullEmail && message.hasFullEmailContent ? () => onViewFullEmail(message.id) : undefined,
        aiSources: context.aiSources,
        aiDraftApplying: context.aiDraftApplying,
        onApplyAiDraft:
            context.canEditTicket && onApplyAiDraft && message.id === context.latestAiDraftId
                ? () => onApplyAiDraft(message)
                : undefined,
    }
}

export type TimelineEntry =
    | { kind: 'message'; at: string; message: ChatMessage }
    | { kind: 'extra'; at: string; extra: TimelineExtra }

/**
 * Messages and extras share one chronological stream, so an agent's findings sit at the point in
 * the conversation they arrived rather than always at the bottom. Ties keep messages first, and
 * the original order within each kind, so a same-second reply never reshuffles.
 */
export function orderTimeline(messages: ChatMessage[], extras: TimelineExtra[]): TimelineEntry[] {
    const entries: TimelineEntry[] = [
        ...messages.map((message): TimelineEntry => ({ kind: 'message', at: message.createdAt, message })),
        ...extras.map((extra): TimelineEntry => ({ kind: 'extra', at: extra.at, extra })),
    ]
    const rank = (entry: TimelineEntry): number => (entry.kind === 'message' ? 0 : 1)
    // Array.prototype.sort is stable, so equal (time, rank) pairs keep the order they were
    // concatenated in; only the message-before-extra tiebreak needs stating.
    return entries.sort((a, b) => new Date(a.at).getTime() - new Date(b.at).getTime() || rank(a) - rank(b))
}

/**
 * Whether a message reads as a follow-up to the entry before it, so it drops its avatar and header.
 * A private note never continues a public reply, or the other way round, so the note keeps its badge.
 */
export function isContinuation(previous: TimelineEntry | undefined, message: ChatMessage): boolean {
    if (previous?.kind !== 'message' || !!previous.message.isPrivate !== !!message.isPrivate) {
        return false
    }
    return isThreadItemContinuation(
        { authorKey: messageAuthorKey(previous.message), createdAt: previous.message.createdAt },
        { authorKey: messageAuthorKey(message), createdAt: message.createdAt }
    )
}

/** Customers and the assistant have no user id, so their name stands in for one. */
function messageAuthorKey(message: ChatMessage): string {
    return `${message.authorType}:${message.createdBy?.id ?? message.authorName}`
}
