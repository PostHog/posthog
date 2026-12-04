import { useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'

import { RichContentEditorType } from 'lib/components/RichContentEditor/types'

import type { TicketStatus } from '../../types'
import { getReplyPlaceholder, hasReplyChannelBranding } from '../Channels/ChannelsTag'
import type { SimplifiedRepliesProps } from '../ComposerHeader/ComposerHeader'
import { type SupportEditorProps, serializeToMarkdown } from '../Editor'
import { trimRichContent } from '../Editor/trimRichContent'
import type { SendMenuProps, SendMenuStatusOption } from '../SendMenu/useSendMenuShortcuts'
import { keepTabFocusWithin } from './keepTabFocusWithin'
import type { MessageInputProps } from './MessageInput'
import { ReplySendLabel } from './ReplySendLabel'

export interface SendConfirmation {
    title: string
    description: React.ReactNode
    confirmLabel: string
    onConfirm: () => void
}

export interface MessageInputToggle {
    checked: boolean
    onChange: (checked: boolean) => void
    disabledReason?: string
    /** Explains the option while it is enabled. A disabled control shows its reason instead. */
    hint: string | null
}

export interface MessageInputState {
    isEditing: boolean
    isPrivate: boolean
    tone: 'default' | 'warning' | 'success'
    sendVerb: string
    sendLabel: JSX.Element
    sendsThroughMenu: boolean
    sendBlockedReason: string | JSX.Element | undefined
    handleSubmit: (statusAfterSend?: TicketStatus) => void
    /** Statuses a split send button can also set. Empty while editing. */
    sendWithStatusOptions: SendMenuStatusOption[]
    sendMenuProps: SendMenuProps
    editorProps: SupportEditorProps
    replyHeader: (SimplifiedRepliesProps & Pick<MessageInputProps, 'channel'> & { isPrivate: boolean }) | null
    expand: { isExpanded: boolean; toggle: () => void; label: string; tooltip: string }
    /** The expanded composer's overlay: a click on the backdrop closes it, and Escape and Tab stay inside the composer */
    overlay: {
        backdropProps: { onMouseDown: (e: React.MouseEvent) => void }
        composerProps: { ref: React.RefObject<HTMLDivElement>; onKeyDown: (e: React.KeyboardEvent) => void }
    }
    privateNote: (MessageInputToggle & { label: string }) | null
    draftModeSwitch: MessageInputToggle | null
    cancelEdit: (() => void) | null
    showFullComposer: boolean
    expandComposer: () => void
    collapsedDisabledReason: string | undefined
    portal: {
        inlineSlotRef: React.RefObject<HTMLDivElement>
        portalHost: HTMLDivElement
        /** True once the host is in the document. A quill toolbar orders its buttons by document position, so it waits for this. */
        attached: boolean
    }
}

export function useMessageInput(
    {
        onSendMessage,
        messageSending,
        placeholder,
        channel,
        draftContent,
        onDraftChange,
        isPrivate: controlledIsPrivate,
        onPrivateChange,
        replyDisabledReason,
        sendDisabledReason,
        draftMode = false,
        sendConfirmationMessage,
        unsavedTicketChanges,
        editingMessageId = null,
        collapseUntilActive = false,
        threadId,
        composerPrefillAt = 0,
        composerInsertAt = 0,
        composerInsertContent = null,
        simplifiedReplies,
        buttonText = 'Send',
        minRows = 3,
        showPrivateOption = false,
        onDraftModeChange,
        sendAndSetStatusOptions,
        onCancelEdit,
        onAttachFile,
        enableMacros = false,
        onInsertMacro,
    }: MessageInputProps,
    confirmSend: (confirmation: SendConfirmation) => void
): MessageInputState {
    const [isEmpty, setIsEmpty] = useState(!draftContent)
    const [isUploading, setIsUploading] = useState(false)
    const [localIsPrivate, setLocalIsPrivate] = useState(false)
    const [composerExpanded, setComposerExpanded] = useState(false)
    const [sendMenuOpen, setSendMenuOpen] = useState(false)
    const [isExpanded, setIsExpanded] = useState(false)
    const lastThreadIdRef = useRef(threadId)
    if (lastThreadIdRef.current !== threadId) {
        lastThreadIdRef.current = threadId
        setComposerExpanded(false)
        setIsExpanded(false)
    }
    const editorRef = useRef<RichContentEditorType | null>(null)
    const composerRef = useRef<HTMLDivElement>(null)
    const lastSeededEditId = useRef<string | null>(null)
    const draftContentRef = useRef(draftContent)
    draftContentRef.current = draftContent
    const isEditing = !!editingMessageId
    // The send menu asks before every send, so it replaces draft mode rather than adding a second confirm.
    const draftModeActive = draftMode && !simplifiedReplies
    const sendsThroughMenu = !!simplifiedReplies && !isEditing

    useEffect(() => {
        setIsEmpty(!draftContent)
    }, [draftContent])

    // Moving this one portal target to document.body, instead of portaling conditionally, keeps the editor mounted.
    const [portalHost] = useState(() => document.createElement('div'))
    const inlineSlotRef = useRef<HTMLDivElement>(null)

    const prevIsExpandedRef = useRef(isExpanded)
    useEffect(() => {
        // The toggle button takes focus on click; hand it back so typing continues in the editor.
        if (prevIsExpandedRef.current !== isExpanded) {
            prevIsExpandedRef.current = isExpanded
            editorRef.current?.focus()
        }
    }, [isExpanded])

    useEffect(() => {
        if (composerExpanded) {
            editorRef.current?.focus()
        }
    }, [composerExpanded])

    // SupportEditor only applies initialContent at mount; seed/restore via setContent on edit transitions.
    // Defer seeding so kea listeners can apply setDraftContent before we read it.
    useEffect(() => {
        const editor = editorRef.current
        if (!editor) {
            return
        }

        if (!editingMessageId) {
            if (lastSeededEditId.current !== null) {
                lastSeededEditId.current = null
                const content = draftContentRef.current
                if (content) {
                    editor.setContent(content)
                    queueMicrotask(() => setIsEmpty(editor.isEmpty()))
                } else {
                    editor.clear()
                    setIsEmpty(true)
                }
            }
            return
        }

        if (lastSeededEditId.current === editingMessageId) {
            return
        }
        const targetId = editingMessageId
        queueMicrotask(() => {
            const ed = editorRef.current
            if (!ed || lastSeededEditId.current === targetId) {
                return
            }
            const content = draftContentRef.current
            if (content == null) {
                return
            }
            lastSeededEditId.current = targetId
            ed.setContent(content)
            queueMicrotask(() => setIsEmpty(ed.isEmpty()))
        })
    }, [editingMessageId])

    useEffect(() => {
        if (!composerPrefillAt) {
            return
        }
        const editor = editorRef.current
        const content = draftContentRef.current
        if (!editor || content == null) {
            return
        }
        editor.setContent(content)
        queueMicrotask(() => setIsEmpty(editor.isEmpty()))
    }, [composerPrefillAt])

    useEffect(() => {
        if (!composerInsertAt || !composerInsertContent) {
            return
        }
        const html = composerInsertContent
        // After the edit-restore effect, which queues its own setContent microtask.
        queueMicrotask(() => {
            const editor = editorRef.current
            if (!editor) {
                return
            }
            if (editor.isEmpty()) {
                editor.setContent(html)
            } else {
                editor.insertContent(html)
            }
            queueMicrotask(() => {
                const current = editorRef.current
                if (!current) {
                    return
                }
                const empty = current.isEmpty()
                setIsEmpty(empty)
                onDraftChange?.(empty ? null : current.getJSON())
                current.focus()
            })
        })
    }, [composerInsertAt, composerInsertContent, onDraftChange])

    const isPrivate = controlledIsPrivate ?? localIsPrivate
    const setIsPrivate = onPrivateChange ?? setLocalIsPrivate

    const resolvedPlaceholder =
        placeholder ??
        (isEditing
            ? 'Edit your private note...'
            : isPrivate
              ? 'Type your private note...'
              : getReplyPlaceholder(channel))
    const showChannelLogo = !isPrivate && !isEditing && hasReplyChannelBranding(channel)
    const sendVerb = isEditing ? 'Save' : isPrivate ? 'Attach' : 'Send'

    const handleSubmit = (statusAfterSend?: TicketStatus): void => {
        // These guard the Cmd+Enter path, which bypasses the disabled button.
        if (sendDisabledReason || (replyDisabledReason && !isPrivate && !isEditing)) {
            return
        }
        if (messageSending || isUploading) {
            return
        }
        if (editorRef.current && !isEmpty) {
            const richContent = trimRichContent(editorRef.current.getJSON())
            if (!richContent.content?.length) {
                return
            }
            const content = serializeToMarkdown(richContent)
            const doSend = (): void => {
                onSendMessage(
                    content,
                    richContent,
                    isPrivate,
                    () => {
                        editorRef.current?.clear()
                        setIsEmpty(true)
                        setIsExpanded(false)
                        onDraftChange?.(null)
                        if (onPrivateChange) {
                            onPrivateChange(false)
                        } else {
                            setLocalIsPrivate(false)
                        }
                    },
                    isEditing ? undefined : statusAfterSend
                )
            }
            // Sending with a status saves the whole ticket, so surface any other unsaved edits first.
            if (!isEditing && statusAfterSend && unsavedTicketChanges && unsavedTicketChanges.length > 0) {
                confirmSend({
                    title: `${sendVerb} and save other changes?`,
                    description: (
                        <>
                            <p>
                                {isPrivate ? 'Attaching' : 'Sending'} will also save your other unsaved ticket changes:
                            </p>
                            <ul className="list-disc pl-5">
                                {unsavedTicketChanges.map((change) => (
                                    <li key={change}>{change}</li>
                                ))}
                            </ul>
                            {draftModeActive && !isPrivate && sendConfirmationMessage ? (
                                <p>{sendConfirmationMessage}</p>
                            ) : null}
                        </>
                    ),
                    confirmLabel: `${sendVerb} and save`,
                    onConfirm: doSend,
                })
            } else if (!isEditing && draftModeActive && !isPrivate && sendConfirmationMessage) {
                // Private notes are never sent externally, so they skip the draft-mode confirmation.
                confirmSend({
                    title: 'Ready to send?',
                    description: sendConfirmationMessage,
                    confirmLabel: 'Send',
                    onConfirm: doSend,
                })
            } else {
                doSend()
            }
        }
    }

    const handleUpdate = (empty: boolean): void => {
        setIsEmpty(empty)
        if (onDraftChange && editorRef.current) {
            onDraftChange(empty ? null : editorRef.current.getJSON())
        }
    }

    const sendBlockedReason = sendDisabledReason
        ? sendDisabledReason
        : replyDisabledReason && !isPrivate && !isEditing
          ? replyDisabledReason
          : isEmpty
            ? 'No message'
            : isUploading
              ? 'Uploading file...'
              : undefined
    const sendControlDisabledReason =
        typeof sendDisabledReason === 'string'
            ? sendDisabledReason
            : sendDisabledReason
              ? 'Sending is disabled'
              : undefined

    const closeSendMenu = useCallback((): void => {
        setSendMenuOpen(false)
        editorRef.current?.focus()
    }, [])
    const sendFromMenu = (statusAfterSend?: TicketStatus): void => {
        setSendMenuOpen(false)
        handleSubmit(statusAfterSend)
    }

    const showFullComposer =
        !collapseUntilActive || composerExpanded || !!draftContent || !!editingMessageId || !!composerInsertAt

    // A layout effect, so the node is in the document before the editor's mount effects try to focus it.
    const [portalAttached, setPortalAttached] = useState(false)
    useLayoutEffect(() => {
        const target = isExpanded ? document.body : inlineSlotRef.current
        // Moving the node drops focus from the editor, so it only moves when its target changes.
        if (target && portalHost.parentNode !== target) {
            target.appendChild(portalHost)
        }
        setPortalAttached(portalHost.isConnected)
    }, [isExpanded, showFullComposer, portalHost])
    useLayoutEffect(() => () => portalHost.remove(), [portalHost])

    const tone = isPrivate || isEditing ? 'warning' : draftModeActive ? 'success' : 'default'
    const expandLabel = isExpanded ? 'Collapse editor' : 'Expand editor'

    return {
        isEditing,
        isPrivate,
        tone,
        sendVerb,
        sendLabel: (
            <ReplySendLabel
                buttonText={buttonText}
                isEditing={isEditing}
                isPrivate={isPrivate}
                showChannelLogo={showChannelLogo}
                channel={channel}
            />
        ),
        sendsThroughMenu,
        sendBlockedReason,
        handleSubmit,
        sendWithStatusOptions: isEditing ? [] : (sendAndSetStatusOptions ?? []),
        sendMenuProps: {
            visible: sendMenuOpen,
            onVisibilityChange: setSendMenuOpen,
            onSend: sendFromMenu,
            onCancel: closeSendMenu,
            composerRef,
            verb: sendVerb,
            isPrivate,
            channel,
            audience: sendConfirmationMessage,
            statusLabel: simplifiedReplies?.statusLabel,
            statusOptions: sendAndSetStatusOptions,
            disabledReason: sendBlockedReason,
            loading: messageSending,
        },
        editorProps: {
            initialContent: draftContent,
            placeholder: resolvedPlaceholder,
            autoFocus: composerExpanded,
            onCreate: (editor) => {
                editorRef.current = editor
            },
            onUpdate: handleUpdate,
            onPressCmdEnter: () => {
                // With the send menu, the shortcut opens it rather than sending: every send is confirmed there.
                if (!sendsThroughMenu) {
                    handleSubmit()
                } else if (!sendBlockedReason) {
                    setSendMenuOpen(true)
                }
            },
            onPressEscape: () => setIsExpanded(false),
            onUploadingChange: setIsUploading,
            onAttachFile,
            disabled: messageSending || !!sendDisabledReason,
            minRows,
            fillHeight: isExpanded,
            enableMacros,
            onInsertMacro,
        },
        replyHeader: simplifiedReplies && !isEditing ? { ...simplifiedReplies, channel, isPrivate } : null,
        expand: {
            isExpanded,
            toggle: () => setIsExpanded((current) => !current),
            label: expandLabel,
            tooltip: isExpanded ? 'Collapse editor (Esc)' : 'Expand editor',
        },
        overlay: {
            backdropProps: {
                onMouseDown: (e) => {
                    if (isExpanded && e.target === e.currentTarget) {
                        setIsExpanded(false)
                    }
                },
            },
            composerProps: {
                ref: composerRef,
                onKeyDown: (e) => {
                    // Popovers portal out of this node, so the DOM check keeps their keys from reaching the overlay.
                    const composer = composerRef.current
                    if (!isExpanded || e.defaultPrevented || !composer?.contains(e.target as Node)) {
                        return
                    }
                    if (e.key === 'Escape') {
                        e.preventDefault()
                        setIsExpanded(false)
                    } else if (e.key === 'Tab') {
                        keepTabFocusWithin(composer, e)
                    }
                },
            },
        },
        privateNote: showPrivateOption
            ? {
                  checked: isPrivate || isEditing,
                  onChange: setIsPrivate,
                  disabledReason: isEditing ? 'Editing a private note' : sendControlDisabledReason,
                  label: isEditing ? 'Editing private note' : 'Attach as private note',
                  hint:
                      isEditing || sendControlDisabledReason
                          ? null
                          : 'Private notes are only visible to your team, not to the customer.',
              }
            : null,
        draftModeSwitch:
            onDraftModeChange && !simplifiedReplies
                ? {
                      checked: draftMode,
                      onChange: onDraftModeChange,
                      disabledReason:
                          sendControlDisabledReason ??
                          (isPrivate || isEditing ? 'Draft mode has no effect on private notes' : undefined),
                      hint:
                          sendControlDisabledReason || isPrivate || isEditing
                              ? null
                              : 'In draft mode, sending asks you to confirm the recipient first.',
                  }
                : null,
        cancelEdit: isEditing && onCancelEdit ? onCancelEdit : null,
        showFullComposer,
        expandComposer: () => setComposerExpanded(true),
        collapsedDisabledReason: sendControlDisabledReason,
        portal: { inlineSlotRef, portalHost, attached: portalAttached },
    }
}
