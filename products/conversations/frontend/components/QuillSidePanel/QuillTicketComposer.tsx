import { JSONContent } from '@tiptap/core'
import { useRef, useState } from 'react'

import { ToolbarButton } from '@posthog/quill'

import { RichContentEditorType } from 'lib/components/RichContentEditor/types'

import { serializeToMarkdown } from '../Editor'
import { QuillSupportEditor } from '../Editor/QuillSupportEditor'

interface QuillTicketComposerProps {
    /** Sends the message as Markdown. Call `onSuccess` once it lands so the composer clears. */
    onSend: (content: string, onSuccess: () => void) => void
    sending: boolean
    placeholder?: string
    buttonText?: string
    minRows?: number
    /** Seeds the editor once at mount, e.g. from a prefilled "Contact support" call to action. */
    draftContent?: JSONContent | string | null
    autoFocus?: boolean
}

/**
 * The customer's composer for a support ticket: the quill support editor, with the send button at the end of
 * its actions row. People can still paste screenshots and format code.
 */
export function QuillTicketComposer({
    onSend,
    sending,
    placeholder,
    buttonText = 'Send',
    minRows = 3,
    draftContent,
    autoFocus = false,
}: QuillTicketComposerProps): JSX.Element {
    const editorRef = useRef<RichContentEditorType | null>(null)
    const [isEmpty, setIsEmpty] = useState(!draftContent)
    const [isUploading, setIsUploading] = useState(false)

    const blockedReason = isEmpty ? 'Write a message first' : isUploading ? 'Uploading image' : null

    const submit = (): void => {
        // Guards the Cmd+Enter path, which skips the button's own disabled state.
        if (sending || blockedReason || !editorRef.current) {
            return
        }
        onSend(serializeToMarkdown(editorRef.current.getJSON()), () => {
            editorRef.current?.clear()
            setIsEmpty(true)
        })
    }

    return (
        <QuillSupportEditor
            initialContent={draftContent}
            placeholder={placeholder}
            autoFocus={autoFocus}
            onCreate={(editor) => {
                editorRef.current = editor
            }}
            onUpdate={setIsEmpty}
            onPressCmdEnter={submit}
            onUploadingChange={setIsUploading}
            disabled={sending}
            minRows={minRows}
            toolbarEnd={
                <ToolbarButton
                    variant="primary"
                    loading={sending}
                    disabledReason={blockedReason}
                    tooltip="Cmd+Enter"
                    onClick={submit}
                    data-attr="support-ticket-send"
                >
                    {buttonText}
                </ToolbarButton>
            }
        />
    )
}
