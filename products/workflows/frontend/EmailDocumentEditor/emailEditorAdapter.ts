import type { Editor, EditorEvents, JSONContent } from '@tiptap/core'
import posthog from 'posthog-js'

import {
    EMAIL_DOCUMENT_DESIGN_KEY,
    EmailDocument,
    emailDocumentFromValue,
    emailDocumentVersion,
    isEmailDocEmpty,
} from './emailDocument'
import { emailDocumentToUnlayer } from './emailDocumentToUnlayer'
import { EmailVariableSyntax, withCheckedHogUrls, withHogVariables } from './emailVariables'
import { htmlToEmailText } from './htmlToEmailText'
import { renderEmailHtml, renderEmailText, safeEmailDoc } from './renderEmailHtml'
import { unlayerToEmailDocument } from './unlayerToEmailDocument'

type Listener = () => void

export function sentDoc(doc: JSONContent, variableSyntax: EmailVariableSyntax): JSONContent {
    return variableSyntax === 'hog' ? withHogVariables(doc) : doc
}

/**
 * The saved form of a document: the same email as an old-editor design, so it stays editable there if the new editor
 * is turned off, with the document and the html it rendered alongside it.
 */
export function designForDocument(
    doc: Record<string, any>,
    html: string,
    variableSyntax: EmailVariableSyntax = 'liquid'
): Record<string, any> | null {
    if (isEmailDocEmpty(doc)) {
        return null
    }
    const document: EmailDocument = {
        version: emailDocumentVersion(doc),
        doc,
        html,
    }
    return { ...emailDocumentToUnlayer(sentDoc(doc, variableSyntax)), [EMAIL_DOCUMENT_DESIGN_KEY]: document }
}

/**
 * The first selection in a document that ends in a block other than a paragraph makes the editor add an empty last
 * paragraph, and that fires `update`. A click isn't an edit: treating it as one would let a save replace a converted
 * email that nobody changed.
 */
/** Set on a change the editor makes by itself, such as recording an image's size once it loads. */
export const AUTOMATIC_CHANGE_META = 'emailAutomaticChange'

export function isDocumentEdit({ transaction }: EditorEvents['update']): boolean {
    return transaction.docChanged && !transaction.getMeta(AUTOMATIC_CHANGE_META)
}

/**
 * Gives `emailTemplaterLogic` the part of Unlayer's editor API it calls, so everything it does around saving
 * (no-op saves, debounced live changes, external edits, save as template) works the same for both editors.
 */
export function createEmailEditorAdapter(
    editor: Editor,
    variableSyntax: EmailVariableSyntax = 'liquid'
): Record<string, any> {
    const listeners: Record<string, Listener[]> = {}
    const emit = (type: string): void => (listeners[type] ?? []).forEach((listener) => listener())

    const onUpdate = (event: EditorEvents['update']): void => {
        if (isDocumentEdit(event)) {
            emit('design:updated')
        }
    }
    // setContent replaces the blocks but not the document's own attributes, which hold the page style.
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
            const rendered = renderEmailHtml(sentDoc(doc, variableSyntax))
            const html = variableSyntax === 'hog' ? withCheckedHogUrls(rendered) : rendered
            callback({ html, design: designForDocument(doc, html, variableSyntax) })
        },
        exportPlainText: (callback: (data: { text: string }) => void) => {
            const doc = sentDoc(editor.getJSON(), variableSyntax)
            try {
                callback({ text: renderEmailText(doc) })
            } catch (error) {
                // The text part only stands in for the html in mail apps that can't show it, so it never stops an edit
                // from saving.
                posthog.captureException(error)
                callback({ text: htmlToEmailText(renderEmailHtml(doc)) })
            }
        },
        loadDesign: (design: Record<string, any>, html?: string, text?: string) => {
            const wrappedHtml = design?.body?.rows?.[0]?.columns?.[0]?.contents?.[0]?.values?.html
            const savedHtml = design?.[EMAIL_DOCUMENT_DESIGN_KEY]?.html ?? wrappedHtml
            const { document } = emailDocumentFromValue({ design, html: html ?? savedHtml })
            // An old-editor template applied to an open email has to show here too.
            const doc = document?.doc ?? unlayerToEmailDocument(design, html ?? wrappedHtml, text).document?.doc
            if (doc) {
                loadDoc(doc)
                emit('design:loaded')
            }
        },
        // Text written in the plain text tab belongs to the person, so edits to the email stop rewriting it. An empty
        // canvas has no html to keep, so it answers false and the email stays text-only.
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
