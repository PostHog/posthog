import { JSONContent } from '@tiptap/core'
import posthog from 'posthog-js'

import { copyToClipboard } from 'lib/utils/copyToClipboard'

import type { ChatMessage } from '../../types'
import { richContentToHtml } from '../Editor/richContentToHtml'

/** Copies a message as plain text and, when it has rich content, as HTML too. */
export function copyChatMessage(message: ChatMessage): void {
    // Generated on demand rather than per render, since only a copy needs it.
    const html = richContentToHtml(message.richContent as JSONContent | null)
    void copyToClipboard(message.content, 'Message', { html: html ?? undefined })
    if (message.authorType === 'AI') {
        // pinned: analytics event name. Dashboards break when it is renamed.
        posthog.capture('support ai note copied', { persist_as: message.persistAs ?? null })
    }
}
