import { JSONContent } from '@tiptap/core'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import type { TicketMacroApi } from 'products/conversations/frontend/generated/api.schemas'

import type { TicketChannel, TicketStatus } from '../../types'
import type { SimplifiedRepliesProps } from '../ComposerHeader/ComposerHeader'
import type { SupportEditorProps } from '../Editor'
import { LemonMessageInput } from './LemonMessageInput'
import { QuillMessageInput } from './QuillMessageInput'

export interface MessageInputProps {
    onSendMessage: (
        content: string,
        richContent: JSONContent | null,
        isPrivate: boolean,
        onSuccess: () => void,
        statusAfterSend?: TicketStatus
    ) => void
    messageSending: boolean
    placeholder?: string
    /** Channel the ticket came from; drives the default placeholder and the send-button logo */
    channel?: TicketChannel
    buttonText?: string
    minRows?: number
    /** Whether to show the "Send as private" checkbox */
    showPrivateOption?: boolean
    /** Draft content to restore (from parent logic for tab persistence) */
    draftContent?: JSONContent | string | null
    /** Called when draft content changes */
    onDraftChange?: (content: JSONContent | null) => void
    /** Whether the private note checkbox is checked (from parent logic for tab persistence) */
    isPrivate?: boolean
    /** Called when private checkbox changes */
    onPrivateChange?: (isPrivate: boolean) => void
    /** Stores a file of any type for the reply. Leave unset to hide the attach button. */
    onAttachFile?: SupportEditorProps['onAttachFile']
    /** Blocks sending customer-facing messages (private notes stay available). Shown as the button's disabled tooltip. */
    replyDisabledReason?: string | JSX.Element
    /** Blocks sending entirely, including private notes (e.g. the user lacks edit access). Takes precedence. */
    sendDisabledReason?: string | JSX.Element
    /** Whether draft mode is on: tints the composer green and confirms the recipient before sending */
    draftMode?: boolean
    /** Called when the draft-mode toggle changes; when provided, the toggle renders left of the send button */
    onDraftModeChange?: (enabled: boolean) => void
    /** Recipient description shown in the draft-mode send confirmation (e.g. "This will send to ...") */
    sendConfirmationMessage?: string
    /** When provided, renders a dropdown next to the send button to send and set the ticket status in one go */
    sendAndSetStatusOptions?: { value: TicketStatus; statusLabel: string }[]
    /** Other unsaved ticket edits that sending with a status would also persist; when non-empty, asks for confirmation first */
    unsavedTicketChanges?: string[]
    /** When set, the composer is editing an existing private note */
    editingMessageId?: string | null
    /** Cancel edit mode and restore the previous draft */
    onCancelEdit?: () => void
    /** Show a one-line field until focused, then the full composer. */
    collapseUntilActive?: boolean
    /** When this changes, the collapsed composer closes. Ticket navigation reuses the same mount. */
    threadId?: string
    /** When this changes, seed the editor from draftContent even if it is already mounted. */
    composerPrefillAt?: number
    /** When this changes, insert composerInsertContent at the cursor, or replace the draft if it is empty. */
    composerInsertAt?: number
    composerInsertContent?: string | null
    /** Shown on the left of the send bar. The agent ticket scene passes the macro menu. */
    macroPicker?: React.ReactNode
    enableMacros?: boolean
    onInsertMacro?: (macro: TicketMacroApi) => void
    /** When set, a header names where the reply goes, and Send opens a menu of every way to send. Replaces draft mode. */
    simplifiedReplies?: SimplifiedRepliesProps
}

export function MessageInput(props: MessageInputProps): JSX.Element {
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    return todayRailNav ? <QuillMessageInput {...props} /> : <LemonMessageInput {...props} />
}
