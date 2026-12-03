import { useValues } from 'kea'
import { ChangeEvent, FocusEvent, KeyboardEvent, MutableRefObject, useEffect, useRef, useState } from 'react'

import { IconCheck, IconComment, IconSend, IconTrash } from '@posthog/icons'
import { LemonButton, ProfilePicture } from '@posthog/lemon-ui'

import { wasNotebookNodeJustInserted } from 'lib/components/MarkdownNotebook/freshlyInserted'
import {
    NotebookComponentBlockNode,
    NotebookComponentRenderProps,
    NotebookPropValue,
} from 'lib/components/MarkdownNotebook/types'
import { TZLabel } from 'lib/components/TZLabel'
import { dayjs } from 'lib/dayjs'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { uuid } from 'lib/utils/dom'
import { userLogic } from 'scenes/userLogic'

import { QuillNotebookDiscussionComment } from './QuillNotebookDiscussionComment'

/**
 * One human reply inside a `<Comment ref="…" replies={[…]} />` tag. Replies live in the
 * markdown itself, keyed by `id` so concurrent replies from different people merge
 * instead of clobbering each other (see mergeIdKeyedArrayPropValues in collaboration.ts).
 */
export type NotebookCommentReply = {
    id: string
    text: string
    author?: string
    authorId?: number
    at?: string
}

export function getNotebookCommentReplies(value: NotebookPropValue | undefined): NotebookCommentReply[] {
    if (!Array.isArray(value)) {
        return []
    }

    return value.flatMap((entry): NotebookCommentReply[] => {
        if (!entry || typeof entry !== 'object' || Array.isArray(entry)) {
            return []
        }
        const { id, text, author, authorId, at } = entry as Record<string, NotebookPropValue>
        if (typeof id !== 'string' || typeof text !== 'string') {
            return []
        }
        return [
            {
                id,
                text,
                author: typeof author === 'string' ? author : undefined,
                authorId: typeof authorId === 'number' ? authorId : undefined,
                at: typeof at === 'string' ? at : undefined,
            },
        ]
    })
}

export function getNotebookDiscussionCommentTitle(node: NotebookComponentBlockNode): string | null {
    const firstReply = getNotebookCommentReplies(node.props.replies)[0]
    return firstReply ? firstReply.text : 'Comment thread'
}

export type NotebookDiscussionCommentState = {
    replies: NotebookCommentReply[]
    draft: string
    draftText: string
    repliesRef: MutableRefObject<HTMLDivElement | null>
    isEditable: boolean
    isResolved: boolean
    showComposer: boolean
    autoFocusComposer: boolean
    setIsHovered: (isHovered: boolean) => void
    setIsComposerOpen: (isOpen: boolean) => void
    submitReply: () => void
    openComposer: () => void
    toggleResolved: () => void
    changeDraft: (event: ChangeEvent<HTMLTextAreaElement>) => void
    handleComposerBlur: (event: FocusEvent<HTMLDivElement>) => void
    handleComposerKeyDown: (event: KeyboardEvent<HTMLTextAreaElement>) => void
}

/** The thread's draft, composer visibility and handlers, shared by the LemonUI and quill threads. */
export function useNotebookDiscussionComment({
    node,
    mode,
    notebookMode,
    updateProps,
}: Pick<
    NotebookComponentRenderProps,
    'node' | 'mode' | 'notebookMode' | 'updateProps'
>): NotebookDiscussionCommentState {
    const { user } = useValues(userLogic)
    const replies = getNotebookCommentReplies(node.props.replies)
    const refId = typeof node.props.ref === 'string' ? node.props.ref : null
    const [draft, setDraft] = useState('')
    const [isHovered, setIsHovered] = useState(false)
    // An always-open reply box on every thread makes the cards tall enough to push each one far
    // below the text it discusses, so it opens only on demand.
    const [isComposerOpen, setIsComposerOpen] = useState(false)
    const [shouldFocusComposer, setShouldFocusComposer] = useState(false)
    const repliesRef = useRef<HTMLDivElement | null>(null)
    const isEditable = (notebookMode ?? mode) === 'edit'
    const isResolved = node.props.resolved === true
    const draftText = draft.trim()
    const showComposer = !isResolved && (isComposerOpen || replies.length === 0 || draftText.length > 0)

    // Light up the anchored highlight while the cursor is over the thread.
    useEffect(() => {
        if (!refId || !isHovered || typeof document === 'undefined') {
            return
        }

        const highlightedElements = Array.from(document.querySelectorAll(`[data-notebook-ref="${CSS.escape(refId)}"]`))
        highlightedElements.forEach((element) => element.classList.add('MarkdownNotebook__ref--active'))
        return () => {
            highlightedElements.forEach((element) => element.classList.remove('MarkdownNotebook__ref--active'))
        }
    }, [refId, isHovered])

    // The replies list is height-capped; new replies should land in view, not below the fold.
    useEffect(() => {
        const element = repliesRef.current
        if (element) {
            element.scrollTop = element.scrollHeight
        }
    }, [replies.length])

    const submitReply = (): void => {
        if (!draftText || !isEditable || isResolved) {
            return
        }

        const reply: NotebookCommentReply = {
            id: uuid(),
            text: draftText,
            author: user?.first_name || user?.email || undefined,
            authorId: user?.id,
            at: dayjs.utc().toISOString(),
        }
        updateProps({ replies: [...replies, reply] })
        setDraft('')
    }

    const openComposer = (): void => {
        setIsComposerOpen(true)
        setShouldFocusComposer(true)
    }

    const handleComposerBlur = (event: FocusEvent<HTMLDivElement>): void => {
        if (event.relatedTarget instanceof Node && event.currentTarget.contains(event.relatedTarget)) {
            return
        }
        if (!draftText) {
            setIsComposerOpen(false)
            setShouldFocusComposer(false)
        }
    }

    const handleComposerKeyDown = (event: KeyboardEvent<HTMLTextAreaElement>): void => {
        event.stopPropagation()

        if (event.key === 'Enter' && !event.nativeEvent.isComposing && !event.shiftKey) {
            event.preventDefault()
            submitReply()
        }
    }

    const toggleResolved = (): void => {
        if (isResolved) {
            openComposer()
        }
        updateProps({ resolved: !isResolved })
    }

    const changeDraft = (event: ChangeEvent<HTMLTextAreaElement>): void => {
        event.stopPropagation()
        setDraft(event.currentTarget.value)
    }

    return {
        replies,
        draft,
        draftText,
        repliesRef,
        isEditable,
        isResolved,
        showComposer,
        autoFocusComposer: shouldFocusComposer || wasNotebookNodeJustInserted(node.id),
        setIsHovered,
        setIsComposerOpen,
        submitReply,
        openComposer,
        toggleResolved,
        changeDraft,
        handleComposerBlur,
        handleComposerKeyDown,
    }
}

/**
 * A Google Docs-style inline comment thread anchored to highlighted text: the thread hangs
 * in the right margin and the `<ref>` tag it points at gets a persistent highlight.
 * Deleting the thread also unwraps the highlight (handled by the editor); removing the
 * highlight leaves the thread in place — it holds people's replies and is deleted
 * separately.
 */
export function NotebookDiscussionComment({
    node,
    mode,
    notebookMode,
    updateProps,
    deleteNode,
}: NotebookComponentRenderProps): JSX.Element {
    const state = useNotebookDiscussionComment({ node, mode, notebookMode, updateProps })
    const quillSurface = useQuillSurface()
    const {
        replies,
        draft,
        repliesRef,
        isEditable,
        isResolved,
        showComposer,
        autoFocusComposer,
        setIsHovered,
        setIsComposerOpen,
        submitReply,
        openComposer,
        toggleResolved,
        changeDraft,
        handleComposerBlur,
        handleComposerKeyDown,
        draftText,
    } = state

    if (quillSurface) {
        return <QuillNotebookDiscussionComment state={state} deleteNode={deleteNode} />
    }

    return (
        <div
            className="MarkdownNotebook__discussion-comment"
            onMouseEnter={() => setIsHovered(true)}
            onMouseLeave={() => setIsHovered(false)}
            data-attr="notebook-discussion-comment"
        >
            <div className="MarkdownNotebook__discussion-comment-replies" ref={repliesRef}>
                {isResolved ? <div className="text-muted">Resolved</div> : null}
                {replies.map((reply) => (
                    <div key={reply.id} className="MarkdownNotebook__discussion-comment-reply">
                        <ProfilePicture user={{ first_name: reply.author }} size="sm" />
                        <div className="MarkdownNotebook__discussion-comment-reply-body">
                            <div className="MarkdownNotebook__discussion-comment-reply-meta">
                                <span className="MarkdownNotebook__discussion-comment-reply-author">
                                    {reply.author ?? 'Someone'}
                                </span>
                                {reply.at ? (
                                    <span className="MarkdownNotebook__discussion-comment-reply-time">
                                        <TZLabel time={reply.at} />
                                    </span>
                                ) : null}
                            </div>
                            <div className="MarkdownNotebook__discussion-comment-reply-text">{reply.text}</div>
                        </div>
                    </div>
                ))}
                {!replies.length && !isEditable ? (
                    <div className="MarkdownNotebook__discussion-comment-empty">No replies yet</div>
                ) : null}
            </div>
            {isEditable ? (
                <div className="MarkdownNotebook__discussion-comment-composer" onBlur={handleComposerBlur}>
                    {showComposer ? (
                        <div className="flex flex-col rounded input-like">
                            <textarea
                                className="LemonTextArea MarkdownNotebook__discussion-comment-input w-full rounded"
                                value={draft}
                                onChange={changeDraft}
                                onKeyDown={handleComposerKeyDown}
                                onFocus={() => setIsComposerOpen(true)}
                                placeholder={replies.length ? 'Reply...' : 'Comment...'}
                                rows={1}
                                autoFocus={autoFocusComposer}
                                data-attr="notebook-discussion-comment-input"
                            />
                        </div>
                    ) : null}
                    <div className="MarkdownNotebook__discussion-comment-actions">
                        {!showComposer && !isResolved ? (
                            <LemonButton
                                size="xsmall"
                                icon={<IconComment />}
                                onClick={openComposer}
                                data-attr="notebook-discussion-comment-reply"
                            >
                                Reply
                            </LemonButton>
                        ) : null}
                        <LemonButton
                            size="xsmall"
                            icon={<IconCheck />}
                            onClick={toggleResolved}
                            data-attr="notebook-discussion-comment-resolve"
                        >
                            {isResolved ? 'Reopen' : 'Resolve'}
                        </LemonButton>
                        <LemonButton
                            size="xsmall"
                            icon={<IconTrash />}
                            tooltip="Delete thread"
                            aria-label="Delete thread"
                            onClick={deleteNode}
                        />
                        {showComposer ? (
                            <LemonButton
                                size="xsmall"
                                type="primary"
                                icon={<IconSend />}
                                onClick={submitReply}
                                disabledReason={draftText ? undefined : 'Write a reply first'}
                                aria-label="Send reply"
                            />
                        ) : null}
                    </div>
                </div>
            ) : null}
        </div>
    )
}
