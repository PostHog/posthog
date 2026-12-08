import { IconWarning } from '@posthog/icons'
import { Button, Text } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { AiReplyFeedback } from '../AiReplyFeedback/AiReplyFeedback'
import { aiCitationClickProps } from '../Chat/aiCitationClickProps'
import { aiDraftAction } from '../Chat/aiDraftAction'
import { aiKnowledgeHintClickProps, aiKnowledgeHintReason, aiKnowledgeHintText } from '../Chat/aiKnowledgeHint'
import { citationDisplay } from '../Chat/citationDisplay'
import type { MessageProps } from '../Chat/Message'

type QuillTicketMessageFooterProps = Omit<MessageProps, 'isCustomer' | 'onEdit' | 'onDelete'>

/** What follows a ticket message's body: its citations, actions on it, AI feedback, and delivery status. */
export function QuillTicketMessageFooter({
    message,
    deliveryStatus,
    showAiReplyFeedback = false,
    aiReplyFeedbackRating = null,
    aiReplyFeedbackDisabledReason,
    onSubmitAiReplyFeedback,
    fullEmailLoading = false,
    onViewFullEmail,
    aiSources = [],
    aiDraftApplying = false,
    onApplyAiDraft,
}: QuillTicketMessageFooterProps): JSX.Element {
    const draftAction = aiDraftAction(message)
    const citations = (message.citations ?? []).filter((item) => item.trim())
    const knowledgeHint = aiKnowledgeHintReason(message)

    return (
        <>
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
            {knowledgeHint && (
                <Text size="xs" variant="muted" render={<p className="m-0 pt-1" />}>
                    {aiKnowledgeHintText[knowledgeHint]}{' '}
                    <Button
                        variant="link-muted"
                        size="inline"
                        nativeButton={false}
                        render={
                            <LinkPrimitive
                                to={urls.businessKnowledge()}
                                target="_blank"
                                {...aiKnowledgeHintClickProps(knowledgeHint)}
                            />
                        }
                        data-attr="support-ai-knowledge-hint"
                        className="inline whitespace-normal"
                    >
                        Add this topic to Business knowledge
                    </Button>{' '}
                    to improve future answers.
                </Text>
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
                            data-attr={draftAction === 'question' ? 'ai-draft-use-question' : 'ai-draft-use-as-reply'}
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
        </>
    )
}
