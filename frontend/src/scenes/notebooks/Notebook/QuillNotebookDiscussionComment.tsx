import { IconCheck, IconComment, IconSend, IconTrash } from '@posthog/icons'
import {
    Badge,
    Button,
    Text,
    Textarea,
    ThreadItem,
    ThreadItemAuthor,
    ThreadItemBody,
    ThreadItemContent,
    ThreadItemGroup,
    ThreadItemGutter,
    ThreadItemHeader,
    ThreadItemTimestamp,
} from '@posthog/quill'

import { QuillPersonAvatar } from 'lib/components/QuillPersonAvatar/QuillPersonAvatar'
import { TZLabel } from 'lib/components/TZLabel'

import type { NotebookCommentReply, NotebookDiscussionCommentState } from './MarkdownNotebookDiscussionComment'

function QuillNotebookCommentReply({ reply }: { reply: NotebookCommentReply }): JSX.Element {
    const author = reply.author ?? 'Someone'
    return (
        <ThreadItem>
            <ThreadItemGutter>
                <QuillPersonAvatar name={author} size="xs" />
            </ThreadItemGutter>
            <ThreadItemContent className="min-w-0">
                <ThreadItemHeader className="flex-wrap">
                    <ThreadItemAuthor className="ph-no-capture">{author}</ThreadItemAuthor>
                    {reply.at ? (
                        <ThreadItemTimestamp dateTime={reply.at}>
                            <TZLabel time={reply.at} />
                        </ThreadItemTimestamp>
                    ) : null}
                </ThreadItemHeader>
                <ThreadItemBody className="whitespace-pre-wrap wrap-anywhere">{reply.text}</ThreadItemBody>
            </ThreadItemContent>
        </ThreadItem>
    )
}

function QuillNotebookCommentComposer({
    state,
    deleteNode,
}: {
    state: NotebookDiscussionCommentState
    deleteNode: () => void
}): JSX.Element {
    const { replies, draft, draftText, isResolved, showComposer } = state
    return (
        <div className="flex flex-col gap-1.5" onBlur={state.handleComposerBlur}>
            {showComposer ? (
                <Textarea
                    className="max-h-36 resize-none field-sizing-content"
                    value={draft}
                    onChange={state.changeDraft}
                    onKeyDown={state.handleComposerKeyDown}
                    onFocus={() => state.setIsComposerOpen(true)}
                    placeholder={replies.length ? 'Reply...' : 'Comment...'}
                    aria-label={replies.length ? 'Reply' : 'Comment'}
                    rows={1}
                    autoFocus={state.autoFocusComposer}
                    data-attr="notebook-discussion-comment-input"
                />
            ) : null}
            <div className="flex flex-wrap items-center justify-end gap-1">
                {!showComposer && !isResolved ? (
                    <Button size="sm" onClick={state.openComposer} data-attr="notebook-discussion-comment-reply">
                        <IconComment />
                        Reply
                    </Button>
                ) : null}
                <Button size="sm" onClick={state.toggleResolved} data-attr="notebook-discussion-comment-resolve">
                    <IconCheck />
                    {isResolved ? 'Reopen' : 'Resolve'}
                </Button>
                <Button size="icon-sm" tooltip="Delete thread" aria-label="Delete thread" onClick={deleteNode}>
                    <IconTrash />
                </Button>
                {showComposer ? (
                    <Button
                        size="icon-sm"
                        variant="primary"
                        tooltip="Send reply"
                        aria-label="Send reply"
                        onClick={state.submitReply}
                        disabledReason={draftText ? undefined : 'Write a reply first'}
                    >
                        <IconSend />
                    </Button>
                ) : null}
            </div>
        </div>
    )
}

export function QuillNotebookDiscussionComment({
    state,
    deleteNode,
}: {
    state: NotebookDiscussionCommentState
    deleteNode: () => void
}): JSX.Element {
    const { replies, isEditable, isResolved } = state

    return (
        <div
            data-quill
            // The editor's stylesheet uses this class to flash the thread when its highlight is clicked.
            className="MarkdownNotebook__discussion-comment"
            onMouseEnter={() => state.setIsHovered(true)}
            onMouseLeave={() => state.setIsHovered(false)}
            data-attr="notebook-discussion-comment"
        >
            {isResolved ? <Badge variant="completed">Resolved</Badge> : null}
            <div ref={state.repliesRef} className="max-h-56 overflow-y-auto">
                {replies.length ? (
                    <ThreadItemGroup>
                        {replies.map((reply) => (
                            <QuillNotebookCommentReply key={reply.id} reply={reply} />
                        ))}
                    </ThreadItemGroup>
                ) : !isEditable ? (
                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                        No replies yet
                    </Text>
                ) : null}
            </div>
            {isEditable ? <QuillNotebookCommentComposer state={state} deleteNode={deleteNode} /> : null}
        </div>
    )
}
