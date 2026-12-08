import { JSONContent } from '@tiptap/core'
import { Placeholder } from '@tiptap/extensions'
import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'
import { type CSSProperties, useCallback, useEffect, useRef, useState } from 'react'

import { useRichContentEditor } from 'lib/components/RichContentEditor'
import { RichContentEditorType, TTEditor } from 'lib/components/RichContentEditor/types'
import { createEditor } from 'lib/components/RichContentEditor/utils'
import { useUploadFiles } from 'lib/hooks/useUploadFiles'
import { emojiUsageLogic } from 'lib/lemon-ui/LemonTextArea/emojiUsageLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'

import type { TicketMacroApi } from 'products/conversations/frontend/generated/api.schemas'

import { MacroSuggestionExtension } from '../Macros/MacroSuggestionExtension'
import {
    DEFAULT_INITIAL_CONTENT,
    EscapeShortcutExtension,
    LinkShortcutExtension,
    MAX_ATTACHMENT_BYTES,
    SUPPORT_EXTENSIONS,
    type SupportEditorAttachment,
} from './supportEditorExtensions'

export interface UseSupportEditorOptions {
    /** Seeds the editor at mount. A string, such as a saved Markdown draft, is parsed into the document. */
    initialContent?: JSONContent | string | null
    placeholder?: string
    onCreate?: (editor: RichContentEditorType) => void
    onUpdate?: (isEmpty: boolean) => void
    onPressCmdEnter?: () => void
    /** Called on Escape in the text, unless an open suggestion menu takes it */
    onPressEscape?: () => void
    onUploadingChange?: (uploading: boolean) => void
    /** Stores a file of any type. When set, the toolbar can attach files, which go into the message as download links. */
    onAttachFile?: (file: File) => Promise<SupportEditorAttachment>
    disabled?: boolean
    autoFocus?: boolean
    /** Slash commands that insert team macros. Off for customer-facing composers. */
    enableMacros?: boolean
    onInsertMacro?: (macro: TicketMacroApi) => void
}

export interface SupportEditorSizeProps {
    minRows?: number
    /** Past this, the text scrolls so the toolbar and send bar stay on screen. */
    maxRows?: number
    /** Grow the text area to fill the parent's height instead of capping it at maxRows */
    fillHeight?: boolean
}

export type SupportEditorProps = UseSupportEditorOptions &
    SupportEditorSizeProps & {
        toolbarEnd?: React.ReactNode
        className?: string
        header?: React.ReactNode
    }

export function supportEditorContentSize({ minRows, maxRows = 12, fillHeight = false }: SupportEditorSizeProps): {
    className: string | false
    style: CSSProperties
} {
    return {
        className: fillHeight ? 'min-h-0 flex-1 overflow-y-auto' : 'SupportEditor__content--scroll',
        style: {
            ...(minRows ? { minHeight: `${minRows * 1.5}em` } : {}),
            ...(!fillHeight ? { '--support-editor-max-height': `${maxRows * 1.5}em` } : {}),
        } as CSSProperties,
    }
}

interface UploadState {
    setFiles: (files: File[]) => void
    files: File[]
    uploading: boolean
}

export interface SupportEditorState {
    editor: ReturnType<typeof useRichContentEditor>
    ttEditor: TTEditor | null
    dropRef: React.RefObject<HTMLDivElement>
    isDragging: boolean
    dragHandlers: {
        onDragEnter: (e: React.DragEvent) => void
        onDragLeave: (e: React.DragEvent) => void
        onDragOver: (e: React.DragEvent) => void
        onDrop: () => void
    }
    objectStorageAvailable: boolean
    insertEmoji: (emoji: string) => void
    link: {
        open: boolean
        url: string
        setUrl: (url: string) => void
        openPopover: () => void
        close: () => void
        apply: () => void
        remove: () => void
    }
    images: UploadState
    attachments: UploadState
}

/** The support editor's behavior: TipTap setup, image and file uploads, the link popover, drag and paste. Both editor views share it. */
export function useSupportEditor({
    initialContent,
    placeholder,
    onCreate,
    onUpdate,
    onPressCmdEnter,
    onPressEscape,
    onUploadingChange,
    onAttachFile,
    disabled = false,
    autoFocus = false,
    enableMacros = false,
    onInsertMacro,
    notifyError,
}: UseSupportEditorOptions & {
    notifyError: (message: string) => void
}): SupportEditorState {
    const [isDragging, setIsDragging] = useState<boolean>(false)
    const [ttEditor, setTTEditor] = useState<TTEditor | null>(null)
    // Toolbar buttons read their pressed state from the selection, so a selection change has to re-render them.
    const [, setEditorState] = useState(0)
    const [linkPopoverOpen, setLinkPopoverOpen] = useState(false)
    const [linkUrl, setLinkUrl] = useState('')
    const { objectStorageAvailable } = useValues(preflightLogic)
    const { emojiUsed } = useActions(emojiUsageLogic)

    const openLinkPopover = useCallback(() => {
        const existingHref = ttEditor?.getAttributes('link').href
        setLinkUrl(existingHref || '')
        setLinkPopoverOpen(true)
    }, [ttEditor])

    const closeLinkPopover = useCallback(() => {
        setLinkPopoverOpen(false)
        setLinkUrl('')
    }, [])

    const applyLink = (): void => {
        if (ttEditor && linkUrl) {
            ttEditor.chain().focus().setLink({ href: linkUrl }).run()
        }
        closeLinkPopover()
    }

    const removeLink = (): void => {
        ttEditor?.chain().focus().unsetLink().run()
        closeLinkPopover()
    }

    // The extension is created once, so it calls through a ref to reach the current popover state.
    const linkShortcutCallbackRef = useRef<() => void>(() => {})
    const handleLinkShortcut = useCallback(() => {
        linkShortcutCallbackRef.current()
    }, [])

    const onInsertMacroRef = useRef(onInsertMacro)
    onInsertMacroRef.current = onInsertMacro
    const onPressEscapeRef = useRef(onPressEscape)
    onPressEscapeRef.current = onPressEscape

    const editor = useRichContentEditor({
        extensions: [
            ...SUPPORT_EXTENSIONS,
            Placeholder.configure({ placeholder }),
            LinkShortcutExtension.configure({ onLinkShortcut: handleLinkShortcut }),
            EscapeShortcutExtension.configure({ onPressEscape: () => onPressEscapeRef.current?.() }),
            ...(enableMacros
                ? [MacroSuggestionExtension.configure({ getOnInsert: () => onInsertMacroRef.current })]
                : []),
        ],
        onPressCmdEnter,
        disabled,
        initialContent: typeof initialContent === 'object' && initialContent ? initialContent : DEFAULT_INITIAL_CONTENT,
        onCreate: (editor) => {
            const richEditor = createEditor(editor)
            if (typeof initialContent === 'string' && initialContent) {
                richEditor.setContent(initialContent)
            }
            onCreate?.(richEditor)
            setTTEditor(editor)
        },
        onUpdate: () => {
            if (onUpdate && ttEditor) {
                onUpdate(ttEditor.isEmpty)
            }
            setEditorState((n) => n + 1)
        },
        onSelectionUpdate: () => {
            setEditorState((n) => n + 1)
        },
        autoFocus,
    })

    const dropRef = useRef<HTMLDivElement>(null)

    const { setFilesToUpload, filesToUpload, uploading } = useUploadFiles({
        onUpload: (url, fileName) => {
            if (ttEditor) {
                ttEditor.chain().focus().setImage({ src: url, alt: fileName }).run()
            }
            posthog.capture('rich text image uploaded', { name: fileName })
        },
        onError: (detail) => {
            posthog.capture('rich text image upload failed', { error: detail })
            notifyError(`Error uploading image: ${detail}`)
        },
    })

    useEffect(() => {
        linkShortcutCallbackRef.current = openLinkPopover
    }, [openLinkPopover])

    const {
        setFilesToUpload: setFilesToAttach,
        filesToUpload: filesToAttach,
        uploading: attaching,
    } = useUploadFiles({
        uploadFn: onAttachFile
            ? async (file) => {
                  if (file.size > MAX_ATTACHMENT_BYTES) {
                      throw new Error('File is larger than 20 MiB')
                  }
                  const attachment = await onAttachFile(file)
                  return { id: attachment.id, image_location: attachment.url, name: attachment.name }
              }
            : undefined,
        onUpload: (url, fileName) => {
            // Same shape as files that arrive from Slack, Teams and email, so every channel renders it as a link.
            ttEditor
                ?.chain()
                .focus()
                .insertContent({
                    type: 'paragraph',
                    content: [{ type: 'text', text: fileName, marks: [{ type: 'link', attrs: { href: url } }] }],
                })
                .run()
            posthog.capture('support reply file attached')
        },
        onError: (detail) => {
            posthog.capture('support reply file attach failed', { error: detail })
            notifyError(`Error attaching file: ${detail}`)
        },
    })

    useEffect(() => {
        onUploadingChange?.(uploading || attaching)
    }, [uploading, attaching, onUploadingChange])

    const dragHandlers = {
        onDragEnter: (e: React.DragEvent): void => {
            e.preventDefault()
            if (e.dataTransfer.types.includes('Files')) {
                setIsDragging(true)
            }
        },
        onDragLeave: (e: React.DragEvent): void => {
            e.preventDefault()
            // Leaving into a child also fires dragleave, so only the container itself ends the drag.
            if (e.currentTarget === e.target) {
                setIsDragging(false)
            }
        },
        onDragOver: (e: React.DragEvent): void => {
            e.preventDefault()
        },
        onDrop: (): void => {
            setIsDragging(false)
        },
    }

    const handlePaste = useCallback(
        (e: ClipboardEvent): void => {
            if (!objectStorageAvailable || !e.clipboardData) {
                return
            }
            const imageItem = Array.from(e.clipboardData.items).find((item) => item.type.startsWith('image/'))
            if (imageItem) {
                const imageFile = imageItem.getAsFile()
                if (imageFile) {
                    e.preventDefault()
                    setFilesToUpload([imageFile])
                }
            }
        },
        [objectStorageAvailable, setFilesToUpload]
    )

    useEffect(() => {
        const el = dropRef.current
        if (!el) {
            return
        }
        el.addEventListener('paste', handlePaste)
        return () => el.removeEventListener('paste', handlePaste)
    }, [handlePaste])

    const insertEmoji = (emoji: string): void => {
        if (ttEditor) {
            ttEditor.commands.insertContent(emoji)
            emojiUsed(emoji)
        }
    }

    return {
        editor,
        ttEditor,
        dropRef,
        isDragging,
        dragHandlers,
        objectStorageAvailable,
        insertEmoji,
        link: {
            open: linkPopoverOpen,
            url: linkUrl,
            setUrl: setLinkUrl,
            openPopover: openLinkPopover,
            close: closeLinkPopover,
            apply: applyLink,
            remove: removeLink,
        },
        images: { setFiles: setFilesToUpload, files: filesToUpload, uploading },
        attachments: { setFiles: setFilesToAttach, files: filesToAttach, uploading: attaching },
    }
}
