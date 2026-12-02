import { JSONContent } from '@tiptap/core'
import posthog from 'posthog-js'

import { IconCopy, IconLock, IconPencil, IconSparkles, IconTrash, IconWarning } from '@posthog/icons'
import {
    Avatar,
    AvatarFallback,
    Badge,
    Button,
    Text,
    ThreadItem,
    ThreadItemAction,
    ThreadItemActions,
    ThreadItemAuthor,
    ThreadItemBody,
    ThreadItemContent,
    ThreadItemGutter,
    ThreadItemHeader,
    ThreadItemTimestamp,
    cn,
} from '@posthog/quill'

import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'
import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { copyToClipboard } from 'lib/utils/copyToClipboard'

import { AiReplyFeedback } from '../AiReplyFeedback/AiReplyFeedback'
import { aiCitationClickProps } from '../Chat/aiCitationClickProps'
import { aiDraftAction } from '../Chat/aiDraftAction'
import { citationDisplay } from '../Chat/citationDisplay'
import type { MessageProps } from '../Chat/Message'
import { SupportMarkdown, SupportRichContentPreview } from '../Editor'
import { richContentToHtml } from '../Editor/richContentToHtml'

interface QuillTicketMessageProps extends MessageProps {
    /** A follow-up from the same author moments later drops its avatar and header, as in a chat feed. */
    isContinuation?: boolean
}

/** One message of a ticket thread, laid out like a Discussions comment. */
export function QuillTicketMessage({
    message,
    isCustomer,
    isContinuation = false,
    deliveryStatus,
    showAiReplyFeedback = false,
    aiReplyFeedbackRating = null,
    aiReplyFeedbackDisabledReason,
    onSubmitAiReplyFeedback,
    onEdit,
    onDelete,
    fullEmailLoading = false,
    onViewFullEmail,
    aiSources = [],
    aiDraftApplying = false,
    onApplyAiDraft,
}: QuillTicketMessageProps): JSX.Element {
    const isAgent = message.authorType === 'AI'
    const isPrivate = !!message.isPrivate
    const draftAction = aiDraftAction(message)
    const citations = (message.citations ?? []).filter((item) => item.trim())

    function copyMessage(): void {
        // Generated on demand rather than per render, since only a copy needs it.
        const html = richContentToHtml(message.richContent as JSONContent | null)
        void copyToClipboard(message.content, 'Message', { html: html ?? undefined })
        if (isAgent) {
            // pinned: analytics event name. Dashboards break when it is renamed.
            posthog.capture('support ai note copied', { persist_as: message.persistAs ?? null })
        }
    }

    return (
        <ThreadItem
            data-attr="support-ticket-message"
            // A note the customer can't see takes a tint, and the tint says who wrote it: the assistant or a teammate.
            className={cn(isPrivate && (isAgent ? 'bg-completed' : 'bg-warning'))}
        >
            <ThreadItemGutter>
                {isContinuation ? (
                    <ThreadItemTimestamp dateTime={message.createdAt} className="text-xs leading-5">
                        <TZLabel time={message.createdAt} timestampStyle="absolute" formatDate="" formatTime="h:mm" />
                    </ThreadItemTimestamp>
                ) : isAgent ? (
                    <Avatar size="default">
                        <AvatarFallback>
                            <IconSparkles />
                        </AvatarFallback>
                    </Avatar>
                ) : (
                    <QuillPersonAvatar name={message.authorName} email={message.createdBy?.email} size="default" />
                )}
            </ThreadItemGutter>
            <ThreadItemContent>
                {isContinuation ? (
                    <span className="sr-only">{message.authorName}</span>
                ) : (
                    <ThreadItemHeader className="flex-wrap">
                        <ThreadItemAuthor className="ph-no-capture truncate">{message.authorName}</ThreadItemAuthor>
                        {isCustomer && <Badge>Customer</Badge>}
                        {isAgent && <Badge variant="completed">AI</Badge>}
                        {isPrivate && (
                            <Badge variant={isAgent ? 'completed' : 'warning'}>
                                <IconLock />
                                Private note
                            </Badge>
                        )}
                        {isAgent && message.confidence != null && (
                            <Badge>{`${(message.confidence * 100).toFixed(0)}% confidence`}</Badge>
                        )}
                        <ThreadItemTimestamp dateTime={message.createdAt}>
                            <TZLabel time={message.createdAt} />
                        </ThreadItemTimestamp>
                        {(message.version ?? 0) > 0 && (
                            <Text size="xs" variant="muted" render={<span />}>
                                Edited
                            </Text>
                        )}
                    </ThreadItemHeader>
                )}
                {/* Every message here is untrusted: customers write them, imports carry them, and agents
                    generate them from customer text. A remote image would load on open and leak the reader's
                    IP, so only PostHog-hosted images render inline. */}
                <ThreadItemBody className="min-w-0 [&_img]:max-h-64 [&_.SupportEditor__image]:max-h-64">
                    {message.richContent ? (
                        <SupportRichContentPreview
                            content={message.richContent as JSONContent}
                            className="text-sm"
                            fallbackContent={message.content}
                            fallbackDisableImages={message.fromExternalImport}
                        />
                    ) : (
                        <SupportMarkdown className="text-sm" disableImages literalHtml={!message.fromGithub}>
                            {message.content}
                        </SupportMarkdown>
                    )}
                </ThreadItemBody>
                {citations.length > 0 && (
                    <ol className="m-0 mt-1 flex flex-col gap-0.5 ps-4 text-xs text-muted-foreground">
                        {citations.map((ref, index) => {
                            const display = citationDisplay(ref, aiSources)
                            return (
                                <li key={`${ref}-${index}`} className="break-all">
                                    {display.to ? (
                                        <Button
                                            variant="link-muted"
                                            size="inline"
                                            nativeButton={false}
                                            render={
                                                <LinkPrimitive
                                                    to={display.to}
                                                    target={display.external ? '_blank' : undefined}
                                                    {...aiCitationClickProps('note', !!display.external)}
                                                />
                                            }
                                            className="whitespace-normal text-start"
                                        >
                                            {display.title}
                                        </Button>
                                    ) : (
                                        display.title
                                    )}
                                </li>
                            )
                        })}
                    </ol>
                )}
                {(onViewFullEmail || (draftAction && onApplyAiDraft)) && (
                    <div className="flex flex-wrap items-center gap-1 pt-1">
                        {onViewFullEmail && (
                            <Button
                                size="sm"
                                variant="outline"
                                onClick={onViewFullEmail}
                                loading={fullEmailLoading}
                                data-attr="support-ticket-view-full-email"
                            >
                                View full email
                            </Button>
                        )}
                        {draftAction && onApplyAiDraft && (
                            <Button
                                size="sm"
                                variant="outline"
                                loading={aiDraftApplying}
                                disabledReason={aiDraftApplying ? 'Inserting draft' : null}
                                onClick={onApplyAiDraft}
                                // pinned: autocapture / Playwright key. Do not rename.
                                data-attr={
                                    draftAction === 'question' ? 'ai-draft-use-question' : 'ai-draft-use-as-reply'
                                }
                            >
                                {draftAction === 'question' ? 'Use question' : 'Use as reply'}
                            </Button>
                        )}
                    </div>
                )}
                {showAiReplyFeedback && onSubmitAiReplyFeedback && (
                    <AiReplyFeedback
                        rating={aiReplyFeedbackRating}
                        disabledReason={aiReplyFeedbackDisabledReason}
                        onSubmit={onSubmitAiReplyFeedback}
                    />
                )}
                {message.emailDeliveryStatus === 'failed' ? (
                    <Text
                        size="xs"
                        variant="destructive"
                        render={<span />}
                        className="flex items-center gap-1 pt-1"
                        title="We couldn't deliver this email reply. Check the email channel settings, and contact support if it keeps happening."
                    >
                        <IconWarning />
                        Failed to send
                    </Text>
                ) : message.emailDeliveryStatus === 'sending' ? (
                    <Text size="xs" variant="muted" render={<span className="block pt-1" />}>
                        Sending…
                    </Text>
                ) : (
                    deliveryStatus && (
                        <Text size="xs" variant="muted" render={<span className="block pt-1" />}>
                            {deliveryStatus === 'read' ? 'Read' : 'Sent'}
                        </Text>
                    )
                )}
            </ThreadItemContent>
            <ThreadItemActions aria-label="Message actions">
                <ThreadItemAction label="Copy message" onClick={copyMessage} data-attr="support-message-copy">
                    <IconCopy />
                </ThreadItemAction>
                {onEdit && (
                    <ThreadItemAction label="Edit note" onClick={onEdit} data-attr="support-message-edit">
                        <IconPencil />
                    </ThreadItemAction>
                )}
                {onDelete && (
                    <ThreadItemAction
                        label="Delete note"
                        variant="destructive"
                        onClick={onDelete}
                        data-attr="support-message-delete"
                    >
                        <IconTrash />
                    </ThreadItemAction>
                )}
            </ThreadItemActions>
        </ThreadItem>
    )
}
