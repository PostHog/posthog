import { useActions, useValues } from 'kea'

import { IconComment, IconEllipsis, IconPencil, IconTrash } from '@posthog/icons'
import {
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    ThreadItemAction,
    ThreadItemActions,
} from '@posthog/quill'

import { commentsLogic } from 'lib/components/Comments/commentsLogic'
import { scopeSyncsToSlack } from 'lib/components/Comments/commentUtils'
import { confirmUnlinkSlackThread } from 'lib/components/Comments/LinkSlackThreadModal'
import { sendCommentToSlackLogic } from 'lib/components/Comments/sendCommentToSlackLogic'
import { FEATURE_FLAGS } from 'lib/constants'
import { IconSlack } from 'lib/lemon-ui/icons'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { CommentType } from '~/types'

import { QuillEmojiPickerPopover } from './QuillEmojiPickerPopover'

/** The comment's hover toolbar: react, reply, and a menu for the rest. */
export function QuillCommentActions({ comment }: { comment: CommentType }): JSX.Element {
    const { disabledReasonFor, sendToSlackDisabledReasonFor } = useValues(commentsLogic)
    const { deleteComment, setEditingComment, sendEmojiReaction, setReplyingComment, unlinkSlackThread } =
        useActions(commentsLogic)
    const { featureFlags } = useValues(featureFlagLogic)
    const { openModal } = useActions(sendCommentToSlackLogic)

    // Only an untracked thread root can go to Slack. Replies follow their parent.
    const canSendToSlack =
        !!featureFlags[FEATURE_FLAGS.DISCUSSIONS_SLACK_SYNC] &&
        scopeSyncsToSlack(comment.scope) &&
        !comment.source_comment &&
        !comment.item_context?.from_slack &&
        !comment.slack_thread
    // The server says who can: whoever linked the thread, or an organization admin.
    const canUnlink = !!featureFlags[FEATURE_FLAGS.DISCUSSIONS_SLACK_SYNC] && !!comment.slack_thread?.can_unlink

    return (
        <ThreadItemActions aria-label="Comment actions">
            <QuillEmojiPickerPopover
                onSelect={(emoji) => sendEmojiReaction(emoji, comment.id)}
                trigger={<ThreadItemAction label="Add reaction" data-attr="comment-react-button" />}
            />
            <ThreadItemAction
                label="Reply in thread"
                onClick={() => setReplyingComment(comment.source_comment ?? comment.id)}
                data-attr="comment-reply-button"
            >
                <IconComment />
            </ThreadItemAction>
            <DropdownMenu>
                <DropdownMenuTrigger
                    render={<ThreadItemAction label="More actions" data-attr="comment-more-actions" />}
                >
                    <IconEllipsis />
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end">
                    {canSendToSlack && (
                        <DropdownMenuItem
                            onClick={() => openModal(comment)}
                            disabledReason={sendToSlackDisabledReasonFor(comment)}
                            data-attr="comment-send-to-slack"
                        >
                            <IconSlack />
                            Send to Slack
                        </DropdownMenuItem>
                    )}
                    {canUnlink && (
                        <DropdownMenuItem
                            onClick={() => confirmUnlinkSlackThread(() => unlinkSlackThread(comment))}
                            data-attr="comment-unlink-slack-thread"
                        >
                            <IconSlack />
                            Unlink Slack thread
                        </DropdownMenuItem>
                    )}
                    <DropdownMenuItem onClick={() => setEditingComment(comment)} data-attr="comment-edit">
                        <IconPencil />
                        Edit
                    </DropdownMenuItem>
                    <DropdownMenuSeparator />
                    <DropdownMenuItem
                        variant="destructive"
                        onClick={() => deleteComment(comment)}
                        disabledReason={disabledReasonFor(comment)}
                        data-attr="comment-delete"
                    >
                        <IconTrash />
                        Delete
                    </DropdownMenuItem>
                </DropdownMenuContent>
            </DropdownMenu>
        </ThreadItemActions>
    )
}
