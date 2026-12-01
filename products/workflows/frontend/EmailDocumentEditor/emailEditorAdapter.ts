import type { Editor, EditorEvents } from '@tiptap/core'
import posthog from 'posthog-js'

import {
    EMAIL_DOCUMENT_DESIGN_KEY,
    EMAIL_DOCUMENT_SECTION_VERSION,
    EMAIL_DOCUMENT_VERSION,
    EmailDocument,
    emailDocumentFromValue,
    hasSection,
    isEmailDocEmpty,
} from './emailDocument'
import { emailDocumentToUnlayer } from './emailDocumentToUnlayer'
import { htmlToEmailText } from './htmlToEmailText'
import { renderEmailHtml, renderEmailText, safeEmailDoc } from './renderEmailHtml'
import { unlayerToEmailDocument } from './unlayerToEmailDocument'

type Listener = () => void

export function designForDocument(doc: Record<string, any>, html: string): Record<string, any> | null {
    if (isEmailDocEmpty(doc)) {
        return null
    }
    const document: EmailDocument = {
        version: hasSection(doc) ? EMAIL_DOCUMENT_SECTION_VERSION : EMAIL_DOCUMENT_VERSION,
        doc,
        html,
    }
    return { ...emailDocumentToUnlayer(doc), [EMAIL_DOCUMENT_DESIGN_KEY]: document }
}

export const AUTOMATIC_CHANGE_META = 'emailAutomaticChange'

export function isDocumentEdit({ transaction }: EditorEvents['update']): boolean {
    return transaction.docChanged && !transaction.getMeta(AUTOMATIC_CHANGE_META)
}

export function createEmailEditorAdapter(editor: Editor): Record<string, any> {
    const listeners: Record<string, Listener[]> = {}
    const emit = (type: string): void => (listeners[type] ?? []).forEach((listener) => listener())

    const onUpdate = (event: EditorEvents['update']): void => {
        if (isDocumentEdit(event)) {
            emit('design:updated')
        }
    }
    const loadDoc = (doc: Record<string, any>): void => {
        editor
            .chain()
            .setMeta('addToHistory', false)
            .setContent(safeEmailDoc(doc), { emitUpdate: false })
            .command(({ tr }) => {
                tr.setDocAttribute('page', doc.attrs?.page ?? {})
                tr.setDocAttribute('ownPlainText', doc.attrs?.ownPlainText === true)
                return true
            })
            .run()
    }
    editor.on('update', onUpdate)

    return {
        addEventListener: (type: string, listener: Listener) => {
            listeners[type] = [...(listeners[type] ?? []), listener]
        },
        exportHtml: (callback: (data: { html: string; design: any }) => void) => {
            const doc = editor.getJSON()
            const html = renderEmailHtml(doc)
            callback({ html, design: designForDocument(doc, html) })
        },
        exportPlainText: (callback: (data: { text: string }) => void) => {
            const doc = editor.getJSON()
            try {
                callback({ text: renderEmailText(doc) })
            } catch (error) {
                posthog.captureException(error)
                callback({ text: htmlToEmailText(renderEmailHtml(doc)) })
            }
        },
        loadDesign: (design: Record<string, any>, html?: string, text?: string) => {
            const wrappedHtml = design?.body?.rows?.[0]?.columns?.[0]?.contents?.[0]?.values?.html
            const savedHtml = design?.[EMAIL_DOCUMENT_DESIGN_KEY]?.html ?? wrappedHtml
            const { document } = emailDocumentFromValue({ design, html: html ?? savedHtml })
            const doc = document?.doc ?? unlayerToEmailDocument(design, html ?? wrappedHtml, text).document?.doc
            if (doc) {
                loadDoc(doc)
                emit('design:loaded')
            }
        },
        keepOwnPlainText: ({ quietly = false, checkOnly = false }: { quietly?: boolean; checkOnly?: boolean } = {}) => {
            if (isEmailDocEmpty(editor.getJSON())) {
                return false
            }
            if (!checkOnly && editor.state.doc.attrs.ownPlainText !== true) {
                const tr = editor.state.tr.setDocAttribute('ownPlainText', true).setMeta('addToHistory', false)
                editor.view.dispatch(quietly ? tr.setMeta(AUTOMATIC_CHANGE_META, true) : tr)
            }
            return true
        },
        loadDocument: (doc: Record<string, any>) => {
            loadDoc(doc)
            emit('design:loaded')
        },
        setMergeTags: () => {},
        registerProvider: () => {},
        registerCallback: () => {},
        destroy: () => {
            editor.off('update', onUpdate)
        },
    }
}
