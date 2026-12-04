import { JSONContent } from '@tiptap/core'

import { IconCopy, IconPencil, IconSparkles, IconTrash } from '@posthog/icons'
import {
    Avatar,
    AvatarFallback,
    ThreadItem,
    ThreadItemAction,
    ThreadItemActions,
    ThreadItemBody,
    ThreadItemContent,
    ThreadItemGutter,
    ThreadItemTimestamp,
    cn,
} from '@posthog/quill'

import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'
import { TZLabel } from 'lib/components/TZLabel'
import { QuillSurfaceContext } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { copyChatMessage } from '../Chat/copyChatMessage'
import type { MessageProps } from '../Chat/Message'
import { SupportMarkdown, SupportRichContentPreview } from '../Editor'
import { QuillTicketMessageFooter } from '../QuillTicketMessageFooter/QuillTicketMessageFooter'
import { QuillTicketMessageHeader } from '../QuillTicketMessageHeader/QuillTicketMessageHeader'

interface QuillTicketMessageProps extends MessageProps {
    /** A follow-up from the same author moments later drops its avatar and header, as in a chat feed. */
    isContinuation?: boolean
}

/** One message of a ticket thread, laid out like a Discussions comment. */
export function QuillTicketMessage({
    message,
    isCustomer,
    isContinuation = false,
    onEdit,
    onDelete,
    ...footerProps
}: QuillTicketMessageProps): JSX.Element {
    const isAgent = message.authorType === 'AI'

    return (
        <ThreadItem
            data-attr="support-ticket-message"
            // A note the customer can't see takes a tint, and the tint says who wrote it: the assistant or a teammate.
            className={cn(message.isPrivate && (isAgent ? 'bg-completed' : 'bg-warning'))}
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
                    <QuillTicketMessageHeader message={message} isCustomer={isCustomer} />
                )}
                {/* Every message here is untrusted: customers write them, imports carry them, and agents
                    generate them from customer text. A remote image would load on open and leak the reader's
                    IP, so only PostHog-hosted images render inline. */}
                <ThreadItemBody className="min-w-0 [&_img]:max-h-64 [&_.SupportEditor__image]:max-h-64">
                    {message.richContent ? (
                        <QuillSurfaceContext.Provider value={true}>
                            <SupportRichContentPreview
                                content={message.richContent as JSONContent}
                                className="text-sm"
                                fallbackContent={message.content}
                                fallbackDisableImages={message.fromExternalImport}
                            />
                        </QuillSurfaceContext.Provider>
                    ) : (
                        <SupportMarkdown className="text-sm" disableImages literalHtml={!message.fromGithub}>
                            {message.content}
                        </SupportMarkdown>
                    )}
                </ThreadItemBody>
                <QuillTicketMessageFooter message={message} {...footerProps} />
            </ThreadItemContent>
            <ThreadItemActions aria-label="Message actions">
                <ThreadItemAction
                    label="Copy message"
                    onClick={() => copyChatMessage(message)}
                    data-attr="support-message-copy"
                >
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
