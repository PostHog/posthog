import {
    MakeLogicType,
    actions,
    afterMount,
    beforeUnmount,
    connect,
    kea,
    listeners,
    path,
    props,
    propsChanged,
    reducers,
    selectors,
} from 'kea'
import { forms } from 'kea-forms'
import type { DeepPartial, DeepPartialMap, FieldName, ValidationErrorType } from 'kea-forms'
import { loaders } from 'kea-loaders'
import { actionToUrl, router, urlToAction } from 'kea-router'
import posthog from 'posthog-js'
import { Editor, EmailEditorProps, EditorRef as _EditorRef } from 'react-email-editor'

import { LemonDialog } from '@posthog/lemon-ui'

import api from 'lib/api'
import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { FeatureFlagsSet, featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { withTimeout } from 'lib/utils/async'
import { objectsEqual } from 'lib/utils/objects'
import { teamLogic } from 'scenes/teamLogic'

import { PreflightStatus, PropertyDefinition, PropertyDefinitionType, Realm } from '~/types'

import { messagingTemplatesList } from 'products/messaging/frontend/generated/api'
import type { MessageTemplateApi } from 'products/messaging/frontend/generated/api.schemas'
import {
    EMAIL_DOCUMENT_DESIGN_KEY,
    EmailDocument,
    emailDocumentFromValue,
    emptyEmailDoc,
    isBlankEmail,
    keepsOwnPlainText,
    starterEmailDoc,
    withoutEmailDocument,
} from 'products/workflows/frontend/EmailDocumentEditor/emailDocument'
import type { EmailVariableSyntax } from 'products/workflows/frontend/EmailDocumentEditor/emailVariables'
import type { EmailDocumentConversion } from 'products/workflows/frontend/EmailDocumentEditor/unlayerToEmailDocument'
import { NEW_TEMPLATE } from 'products/workflows/frontend/TemplateLibrary/constants'
import { MessageTemplate } from 'products/workflows/frontend/TemplateLibrary/types'

import { registerEmailMediaLibrary } from './emailMediaLibrary'
import { senderFrom } from './emailSenderFields'
import type { EmailFieldErrors, EmailTemplate } from './types'

export type { EmailTemplate }

export type UnlayerMergeTags = NonNullable<EmailEditorProps['options']>['mergeTags']

/**
 * email: basic email editor with free-text fields, used for configuring email platform realtime destinations
 * native_email: advanced editor with email integration dropdown, and additional email metafields
 * native_email_template: editor for creating reusable templates, with only subject and preheader, and email content fields
 * native_email_transactional_template: a template sent over the API, which also sets its own sender
 */
export type EmailTemplaterType =
    | 'email'
    | 'native_email'
    | 'native_email_template'
    | 'native_email_transactional_template'
    | 'native_email_sandbox'
export type EmailMetaFieldKey = 'from' | 'to' | 'replyTo' | 'cc' | 'bcc' | 'subject' | 'preheader'
export type EmailMetaField = {
    key: EmailMetaFieldKey
    label: string
    optional: boolean
    helpText?: string
    isAdvancedField?: boolean
}

const EMAIL_META_FIELDS = {
    FROM: { key: 'from', label: 'From', optional: false },
    TO: { key: 'to', label: 'To', optional: false },
    REPLY_TO: {
        key: 'replyTo',
        label: 'Reply-To',
        optional: true,
        isAdvancedField: true,
        helpText: 'Optional reply-to email address. You can comma separate multiple reply-to addresses.',
    },
    CC: {
        key: 'cc',
        label: 'Cc',
        optional: true,
        isAdvancedField: true,
        helpText: 'Comma-separated list of CC recipients.',
    },
    BCC: {
        key: 'bcc',
        label: 'Bcc',
        optional: true,
        isAdvancedField: true,
        helpText: 'Comma-separated list of BCC recipients.',
    },
    PREHEADER: {
        key: 'preheader',
        label: 'Preheader',
        optional: true,
        isAdvancedField: true,
        helpText: 'This is the preview text that appears below the subject line in an inbox.',
    },
    SUBJECT: { key: 'subject', label: 'Subject', optional: false },
} as const

export const EMAIL_TYPE_SUPPORTED_FIELDS: Record<EmailTemplaterType, EmailMetaField[]> = {
    email: [EMAIL_META_FIELDS.FROM, EMAIL_META_FIELDS.TO, EMAIL_META_FIELDS.SUBJECT],
    native_email: [
        EMAIL_META_FIELDS.FROM,
        EMAIL_META_FIELDS.TO,
        EMAIL_META_FIELDS.REPLY_TO,
        EMAIL_META_FIELDS.CC,
        EMAIL_META_FIELDS.BCC,
        EMAIL_META_FIELDS.SUBJECT,
        EMAIL_META_FIELDS.PREHEADER,
    ],
    native_email_template: [EMAIL_META_FIELDS.SUBJECT, EMAIL_META_FIELDS.PREHEADER],
    // The sender and reply-to are edited from the sender summary above these fields.
    native_email_transactional_template: [EMAIL_META_FIELDS.SUBJECT, EMAIL_META_FIELDS.PREHEADER],
    native_email_sandbox: [
        EMAIL_META_FIELDS.FROM,
        EMAIL_META_FIELDS.TO,
        EMAIL_META_FIELDS.SUBJECT,
        EMAIL_META_FIELDS.PREHEADER,
    ],
}

// Helping kea-typegen navigate the exported type
export interface EditorRef extends _EditorRef {}

type JSONTemplate = Parameters<Editor['loadDesign']>[0]

const EDITOR_READ_TIMEOUT_MS = 5000

// The old editor reports its own load as an edit, so a failed read of an unchanged design isn't an unsaved edit.
async function designUnchanged(editor: Editor, lastDesign: JSONTemplate | undefined): Promise<boolean> {
    if (!lastDesign) {
        return false
    }
    try {
        const { design } = await withTimeout(exportEditorHtml(editor), EDITOR_READ_TIMEOUT_MS)
        return objectsEqual(design, lastDesign)
    } catch {
        return false
    }
}

function exportEditorHtml(editor: Editor): Promise<{ html: string; design: JSONTemplate }> {
    return new Promise((resolve) =>
        editor.exportHtml((data: { html: string; design: JSONTemplate }) => {
            let design = data.design
            try {
                // A save drops the undefined keys Unlayer exports, so an unnormalized export never equals it.
                // oxlint-disable-next-line react-doctor/no-json-parse-stringify-clone
                design = JSON.parse(JSON.stringify(design))
            } catch {}
            resolve({ ...data, design })
        })
    )
}

/**
 * Wrap raw html in an Unlayer design holding a single custom HTML block. Emails authored
 * programmatically (API/MCP) often have html but no design; loading a wrapped design shows the
 * email in the canvas instead of a blank editor whose save would clobber the stored html.
 * Mirrors build_html_wrap_design in products/cdp/backend/validation.py.
 */
export function buildHtmlWrapDesign(html: string): JSONTemplate {
    // Fixed ids keep the wrap deterministic: re-wrapping the same html yields an identical
    // design, so backend content-equality checks (revisions, draft diffing) see no change.
    return {
        counters: { u_row: 1, u_column: 1, u_content_html: 1 },
        schemaVersion: 16,
        body: {
            id: 'html-wrap-body',
            headers: [],
            footers: [],
            rows: [
                {
                    id: 'html-wrap-row',
                    cells: [1],
                    columns: [
                        {
                            id: 'html-wrap-column',
                            contents: [
                                {
                                    id: 'html-wrap-content',
                                    type: 'html',
                                    values: {
                                        html,
                                        _meta: { htmlID: 'u_content_html_1', htmlClassNames: 'u_content_html' },
                                    },
                                },
                            ],
                            values: { _meta: { htmlID: 'u_column_1', htmlClassNames: 'u_column' } },
                        },
                    ],
                    values: { _meta: { htmlID: 'u_row_1', htmlClassNames: 'u_row' } },
                },
            ],
            values: {},
        },
    } as unknown as JSONTemplate
}

const UNLAYER_BODY_CLASS = /\bu_body\b/
const UNLAYER_LAYOUT_TAGS = new Set(['!doctype', 'html', 'body', 'table', 'tbody', 'tr', 'td', 'div'])
const TAG_NAME = /<\/?\s*([a-z!][a-z0-9]*)/y
const SKIPPED_ELEMENT_ENDS = new Map([
    ['head', '</head>'],
    ['style', '</style>'],
])

function tagNameAt(html: string, position: number): string | null {
    TAG_NAME.lastIndex = position
    return TAG_NAME.exec(html)?.[1] ?? null
}

const CONDITIONAL_COMMENT_START = '<!--[if'
const CONDITIONAL_COMMENT_MARKERS = ['<![endif]-->', '<!-->']

// Outlook renders what a conditional comment holds, so the scan skips only its markers.
function positionAfterConditionalMarker(html: string, position: number): number | null {
    if (html.startsWith(CONDITIONAL_COMMENT_START, position)) {
        const end = html.indexOf(']>', position + CONDITIONAL_COMMENT_START.length)
        return end === -1 ? -1 : end + 2
    }
    const marker = CONDITIONAL_COMMENT_MARKERS.find((candidate) => html.startsWith(candidate, position))
    return marker === undefined ? null : position + marker.length
}

function positionAfterLayoutMarkup(html: string, position: number): number {
    const afterMarker = positionAfterConditionalMarker(html, position)
    if (afterMarker !== null) {
        return afterMarker
    }
    if (html.startsWith('<!--', position)) {
        const end = html.indexOf('-->', position + 4)
        return end === -1 ? -1 : end + 3
    }
    const tag = tagNameAt(html, position)
    const end = html.indexOf('>', position)
    if (tag === null || end === -1) {
        return -1
    }
    const closing = SKIPPED_ELEMENT_ENDS.get(tag)
    if (closing !== undefined) {
        const closingAt = html.indexOf(closing, end)
        return closingAt === -1 ? -1 : closingAt + closing.length
    }
    return UNLAYER_LAYOUT_TAGS.has(tag) ? end + 1 : -1
}

function isOnlyUnlayerLayout(markup: string): boolean {
    const html = markup.toLowerCase()
    let position = 0
    while (position < html.length) {
        if (html[position] === '<') {
            position = positionAfterLayoutMarkup(html, position)
            if (position === -1) {
                return false
            }
        } else if (html.startsWith('&nbsp;', position)) {
            position += 6
        } else if (/\s/.test(html[position])) {
            position += 1
        } else {
            return false
        }
    }
    return true
}

function isUnlayerRenderOf(html: string, blockHtml: string): boolean {
    const start = html.indexOf(blockHtml)
    if (start === -1) {
        return false
    }
    const aroundBlock = html.slice(0, start) + html.slice(start + blockHtml.length)
    return UNLAYER_BODY_CLASS.test(aroundBlock) && isOnlyUnlayerLayout(aroundBlock)
}

export function editorDesignForEmail(value: Pick<EmailTemplate, 'html' | 'design'>): JSONTemplate | null {
    const { html, design } = value
    if (!design) {
        return html ? buildHtmlWrapDesign(html) : null
    }
    const wrappedHtml = design.body?.rows?.[0]?.columns?.[0]?.contents?.[0]?.values?.html
    if (
        html &&
        typeof wrappedHtml === 'string' &&
        wrappedHtml !== html &&
        objectsEqual(withoutEmailDocument(design), buildHtmlWrapDesign(wrappedHtml)) &&
        !isUnlayerRenderOf(html, wrappedHtml)
    ) {
        return buildHtmlWrapDesign(html)
    }
    return design
}

/**
 * The plain text no editor wrote: the html came in as it is, from an import or the API, and this came with it. An editor
 * that saved the email left its own design behind.
 */
function plainTextFromOutside(value: Pick<EmailTemplate, 'html' | 'text' | 'design'>): string | undefined {
    const { html, text, design } = value
    if (!html?.trim() || !text?.trim()) {
        return undefined
    }
    // Saved by the new editor, and the html changed elsewhere since.
    if (design && EMAIL_DOCUMENT_DESIGN_KEY in design) {
        return keepsOwnPlainText(design) ? text : undefined
    }
    return objectsEqual(editorDesignForEmail(value), buildHtmlWrapDesign(html)) ? text : undefined
}

/** The plain text to save with an edited design. */
function plainTextForEdit(
    exported: { text: string },
    design: JSONTemplate,
    current: EmailTemplate | null | undefined
): string {
    // Owned text stays even when emptied: clearing it in the plain text tab is the person's choice.
    return keepsOwnPlainText(design) && typeof current?.text === 'string' ? current.text : exported.text
}

/**
 * True when the open new editor keeps the html next to the plain text tab's text. With `markOwnText` the
 * document also keeps that text from now on, so later edits to the email don't rewrite it.
 */
function newEditorKeepsHtml(
    values: { usesDocumentEditor: boolean; isEmailEditorReady: boolean; emailEditorRef: EditorRef | null },
    markOwnText: boolean
): boolean {
    const editor = values.emailEditorRef?.editor
    if (!values.usesDocumentEditor || !values.isEmailEditorReady || !editor?.keepOwnPlainText) {
        return false
    }
    return editor.keepOwnPlainText({ checkOnly: !markOwnText }) === true
}

/** A destination's email is a Hog template, so a brace in its css has to be escaped. */
function sentHtmlAndDesign(
    type: EmailTemplaterType,
    { html, design }: { html: string; design: JSONTemplate }
): { html: string; design: JSONTemplate } {
    if (type !== 'email' || !html) {
        return { html, design }
    }
    const sentHtml = escapeHTMLStringCurlies(html)
    const document = (design as Record<string, any> | null)?.[EMAIL_DOCUMENT_DESIGN_KEY]
    // The document keeps the html it was saved with, and an html that differs marks the document as out of date. Only
    // the new editor's own export carries a document with this html; the old editor can hand back a stale one.
    return {
        html: sentHtml,
        design:
            document?.html === html
                ? ({ ...design, [EMAIL_DOCUMENT_DESIGN_KEY]: { ...document, html: sentHtml } } as JSONTemplate)
                : design,
    }
}

export function htmlAsSent(type: EmailTemplaterType, html: string): string {
    if (type !== 'email') {
        return html
    }
    // Undoes the save's escape over the same parts it escaped, so a brace in the copy keeps its meaning.
    return html.includes('\\{') ? mapHogCodeText(html, (text) => text.replace(/\\\{/g, '{')) : html
}

function emailWithEdit(
    { type }: Pick<EmailTemplaterLogicProps, 'type'>,
    template: EmailTemplate,
    exportedHtml: { html: string; design: JSONTemplate },
    exported: { text: string }
): EmailTemplate {
    const { html, design } = sentHtmlAndDesign(type, exportedHtml)
    return {
        ...template,
        html,
        text: plainTextForEdit(exported, design, template),
        design,
    }
}

// URL reflection for the fullscreen editor (?editor=email), so back, Escape, and deep links work.
const EMAIL_EDITOR_URL_PARAM = 'editor'
const EMAIL_EDITOR_URL_VALUE = 'email'

export function withEmailEditorOpen(searchParams: Record<string, any>): Record<string, any> {
    return { ...searchParams, [EMAIL_EDITOR_URL_PARAM]: EMAIL_EDITOR_URL_VALUE }
}

// A property name reads back as `person.properties.foo` only when it is a bare identifier. Anything
// else (spaces, a leading $, punctuation) needs bracket access. Use single quotes, never double: a
// double quote inside an HTML attribute like a link href ends the attribute and breaks the tag, and
// when it survives as an HTML entity the renderer resolves the tag to an empty string. This mirrors
// buildDelayExpression in products/workflows stepDelayLogic.
const BARE_IDENTIFIER_REGEX = /^[A-Za-z_][A-Za-z0-9_]*$/

export function buildPersonPropertyMergeValue(name: string): string {
    if (BARE_IDENTIFIER_REGEX.test(name)) {
        return `{{person.properties.${name}}}`
    }
    const escaped = name.replace(/\\/g, '\\\\').replace(/'/g, "\\'")
    return `{{person.properties['${escaped}']}}`
}

/** The merge tags the visual editor offers. A transactional email gets its own variables instead of person properties. */
export function buildMergeTags(
    personPropertyDefinitions: PropertyDefinition[],
    type: EmailTemplaterType,
    variables: Record<string, any> | undefined
): UnlayerMergeTags {
    const tags: UnlayerMergeTags = {
        unsubscribe_url: {
            name: 'Unsubscribe URL',
            value: '{{unsubscribe_url}}',
            sample: 'https://example.com/unsubscribe/12345',
        },
        unsubscribe_url_one_click: {
            name: 'One-Click Unsubscribe URL',
            value: '{{unsubscribe_url_one_click}}',
            sample: 'https://example.com/unsubscribe/12345?one_click_unsubscribe=1',
        },
    }

    // A transactional email can't read person properties. It reads what the API call passes in
    // `message_data`, which the caller lists under `variables.variables`.
    if (type === 'native_email_transactional_template') {
        Object.keys(variables?.variables ?? {}).forEach((name) => {
            tags[`variables.${name}`] = { name, value: `{{ variables.${name} }}`, sample: name }
        })
        return tags
    }

    // Add person properties as merge tags
    personPropertyDefinitions.forEach((property: PropertyDefinition) => {
        tags[property.name] = {
            name: property.name,
            value: buildPersonPropertyMergeValue(property.name),
            sample: property.example || `Sample ${property.name}`,
        }
    })

    return tags
}

// A new template starts from an old-editor sample. Nobody has written anything yet, so the new editor can open instead.
function isUntouchedNewTemplate(value: EmailTemplate | null | undefined): boolean {
    return !!value?.html && value.html === NEW_TEMPLATE.content.email.html
}

/** One open email, kept by its reads in flight. */
interface EditSession {
    /** Whether it was left with an edit nobody had read. */
    editWaiting: boolean
    readsStarted: number
    /** The newest read handed to the host. An older read that ends later holds older fields, so it is dropped. */
    lastReadHandedOver: number
}

function newEditSession(): EditSession {
    return { editWaiting: false, readsStarted: 0, lastReadHandedOver: 0 }
}

const EMAIL_SAVE_FAILED_MESSAGE = "Couldn't save this email. Your changes are still in the editor, so try again."
const EMAIL_EDIT_LOST_MESSAGE = "Couldn't save this email. Its last edit was lost when you left the editor."

export interface EmailTemplaterLogicProps {
    /** Which email is open. This logic has no key and can outlive its host, so a new value drops the last email's state. */
    emailKey?: string
    value: EmailTemplate | null
    onChange: (value: EmailTemplate) => void
    variables?: Record<string, any>
    type: EmailTemplaterType
    defaultValue?: EmailTemplate | null
    templating?: boolean | 'hog' | 'liquid'
    onChangeTemplating?: (templating: 'hog' | 'liquid') => void
    /**
     * 'modal' (default): preview with an editing modal, changes propagate on save.
     * 'inline': the full editor rendered in place, changes propagate live (debounced) so the
     * parent form's dirty state and save flow see them without a separate editor-level save.
     */
    layout?: 'modal' | 'inline'
    /**
     * Propagate edits live (debounced) in the modal layout too, for hosts that persist changes
     * themselves (the workflow builder's auto-save). The modal loses its save/discard step, and an
     * externally changed props.value.design (e.g. an AI assistant editing the same email) reloads
     * the open Unlayer canvas.
     */
    liveChanges?: boolean
    // Validation messages owned by the parent form, shown next to each field. The templater does
    // not compute these itself; a caller that validates the email step (e.g. the workflow builder)
    // decides what and when to show.
    fieldErrors?: EmailFieldErrors
    /** Shows the sender, recipient and subject in the redesigned look, for hosts behind the redesign flag. */
    quillHeader?: boolean
}

function autoRevealAdvancedFields(
    actions: { revealAdvancedField: (key: EmailMetaFieldKey) => void },
    props: EmailTemplaterLogicProps
): void {
    if (!props.value) {
        return
    }
    for (const field of EMAIL_TYPE_SUPPORTED_FIELDS[props.type]) {
        if (field.isAdvancedField) {
            const value = (props.value as Record<string, any>)[field.key]
            if (value !== undefined && value !== null && value !== '') {
                actions.revealAdvancedField(field.key as EmailMetaFieldKey)
            }
        }
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface emailTemplaterLogicValues {
    featureFlags: FeatureFlagsSet // featureFlagLogic
    preflight: PreflightStatus | null // preflightLogic
    currentProjectId: number | string // teamLogic
    currentTeamIdStrict: number | string // teamLogic
    activeContentTab: 'plaintext' | 'visual'
    appliedTemplate: MessageTemplate | null
    convertedEmailDocument: EmailDocument | null
    documentEditorInitialDoc: Record<string, any>
    documentEditorOffered: boolean
    emailConversion: EmailDocumentConversion | null
    emailConversionPending: boolean
    emailEditorRef: EditorRef | null
    emailMediaLibraryEnabled: boolean
    emailTemplate: EmailTemplate
    emailTemplateAllErrors: Record<string, any>
    emailTemplateChanged: boolean
    emailTemplateErrors: DeepPartialMap<EmailTemplate, ValidationErrorType>
    emailTemplateHasErrors: boolean
    emailTemplateManualErrors: Record<string, any>
    emailTemplateTouched: boolean
    emailTemplateTouches: Record<string, boolean>
    emailTemplateValidationErrors: DeepPartialMap<EmailTemplate, ValidationErrorType>
    emailVariableSyntax: EmailVariableSyntax
    hiddenAdvancedFields: EmailMetaField[]
    isEmailEditorReady: boolean
    isEmailTemplateSubmitting: boolean
    isEmailTemplateValid: boolean
    isModalOpen: boolean
    isSaveTemplateModalOpen: boolean
    isTemplatePickerOpen: boolean
    latestEditUnsaved: boolean
    logicProps: EmailTemplaterLogicProps
    mergeTags: UnlayerMergeTags
    needsEmailConversion: boolean
    personPropertyDefinitions: PropertyDefinition[]
    personPropertyDefinitionsLoading: boolean
    prefersOldEmailEditor: boolean
    revealedAdvancedFields: EmailMetaFieldKey[]
    showEmailTemplateErrors: boolean
    templates: MessageTemplateApi[]
    templatesLoading: boolean
    templatingEngine: 'hog' | 'liquid'
    unlayerEditorProjectId: 275430 | undefined
    unlayerEditorUser:
        | {
              id: string
          }
        | undefined
    usesDocumentEditor: boolean
    visibleFields: EmailMetaField[]
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface emailTemplaterLogicActions {
    applyTemplate: (template: MessageTemplate) => {
        template: MessageTemplate
    }
    clearConvertedEmailDocument: () => {
        value: true
    }
    clearCustomSender: () => {
        value: true
    }
    closeWithConfirmation: () => {
        value: true
    }
    designLoaded: () => {
        value: true
    }
    designUpdated: () => {
        value: true
    }
    emailSwitched: () => {
        value: true
    }
    flushPendingDesignEdit: () => {
        value: true
    }
    hideAdvancedField: (key: EmailMetaFieldKey) => {
        key: EmailMetaFieldKey
    }
    loadPersonPropertyDefinitions: () => any
    loadPersonPropertyDefinitionsFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadPersonPropertyDefinitionsSuccess: (
        personPropertyDefinitions: PropertyDefinition[],
        payload?: any
    ) => {
        personPropertyDefinitions: PropertyDefinition[]
        payload?: any
    }
    loadTemplates: () => any
    loadTemplatesFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadTemplatesSuccess: (
        templates: MessageTemplateApi[],
        payload?: any
    ) => {
        templates: MessageTemplateApi[]
        payload?: any
    }
    onEmailEditorReady: () => {
        value: true
    }
    resetEmailTemplate: (values?: EmailTemplate) => {
        values?: EmailTemplate
    }
    revealAdvancedField: (key: EmailMetaFieldKey) => {
        key: EmailMetaFieldKey
    }
    runEmailConversion: () => {
        value: true
    }
    saveAsTemplate: (
        name: string,
        description: string
    ) => {
        description: string
        name: string
    }
    setActiveContentTab: (tab: 'plaintext' | 'visual') => {
        tab: 'plaintext' | 'visual'
    }
    setEmailConversion: (conversion: EmailDocumentConversion | null) => {
        conversion: EmailDocumentConversion | null
    }
    setEmailEditorRef: (emailEditorRef: EditorRef | null) => {
        emailEditorRef: EditorRef | null
    }
    setEmailTemplateManualErrors: (errors: Record<string, any>) => {
        errors: Record<string, any>
    }
    setEmailTemplateValue: (
        key: FieldName,
        value: any
    ) => {
        name: FieldName
        value: any
    }
    setEmailTemplateValues: (values: DeepPartial<EmailTemplate>) => {
        values: DeepPartial<EmailTemplate>
    }
    setIsModalOpen: (isModalOpen: boolean) => {
        isModalOpen: boolean
    }
    setIsSaveTemplateModalOpen: (isOpen: boolean) => {
        isOpen: boolean
    }
    setIsTemplatePickerOpen: (isOpen: boolean) => {
        isOpen: boolean
    }
    setLatestEditUnsaved: (unsaved: boolean) => {
        unsaved: boolean
    }
    setPrefersOldEmailEditor: (prefersOld: boolean) => {
        prefersOld: boolean
    }
    setTemplatingEngine: (templating: 'hog' | 'liquid') => {
        templating: 'hog' | 'liquid'
    }
    submitEmailTemplate: () => {
        value: boolean
    }
    submitEmailTemplateFailure: (
        error: Error,
        errors: Record<string, any>
    ) => {
        error: Error
        errors: Record<string, any>
    }
    submitEmailTemplateRequest: (emailTemplate: EmailTemplate) => {
        emailTemplate: EmailTemplate
    }
    submitEmailTemplateSuccess: (emailTemplate: EmailTemplate) => {
        emailTemplate: EmailTemplate
    }
    touchEmailTemplateField: (key: string) => {
        key: string
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface emailTemplaterLogicMeta {
    __keaTypeGenInternalSelectorTypes: {
        logicProps: (arg: any) => EmailTemplaterLogicProps
        mergeTags: (
            personPropertyDefinitions: PropertyDefinition[],
            arg: EmailTemplaterType,
            arg2: Record<string, any> | undefined
        ) => UnlayerMergeTags
        unlayerEditorProjectId: (preflight: PreflightStatus | null) => 275430 | undefined
        emailMediaLibraryEnabled: (arg: EmailTemplaterType, unlayerEditorProjectId: 275430 | undefined) => boolean
        unlayerEditorUser: (
            emailMediaLibraryEnabled: boolean,
            currentProjectId: number | string
        ) =>
            | {
                  id: string
              }
            | undefined
        documentEditorOffered: (featureFlags: FeatureFlagsSet) => boolean
        emailVariableSyntax: (arg: EmailTemplaterType) => EmailVariableSyntax
        needsEmailConversion: (
            documentEditorOffered: boolean,
            prefersOldEmailEditor: boolean,
            arg: EmailTemplate | null
        ) => boolean
        emailConversionPending: (
            needsEmailConversion: boolean,
            emailConversion: EmailDocumentConversion | null
        ) => boolean
        usesDocumentEditor: (
            documentEditorOffered: boolean,
            prefersOldEmailEditor: boolean,
            convertedEmailDocument: EmailDocument | null,
            arg: EmailTemplate | null
        ) => boolean
        documentEditorInitialDoc: (
            convertedEmailDocument: EmailDocument | null,
            arg: EmailTemplate | null
        ) => Record<string, any>
        visibleFields: (arg: EmailTemplaterType, revealedAdvancedFields: EmailMetaFieldKey[]) => EmailMetaField[]
        hiddenAdvancedFields: (arg: EmailTemplaterType, visibleFields: EmailMetaField[]) => EmailMetaField[]
    }
}

export type emailTemplaterLogicType = MakeLogicType<
    emailTemplaterLogicValues,
    emailTemplaterLogicActions,
    EmailTemplaterLogicProps,
    emailTemplaterLogicMeta
>

export const emailTemplaterLogic = kea<emailTemplaterLogicType>([
    props({} as EmailTemplaterLogicProps),
    path(['scenes', 'hog-functions', 'email-templater', 'emailTemplaterLogic']),
    connect(() => ({
        values: [
            preflightLogic,
            ['preflight'],
            teamLogic,
            ['currentProjectId', 'currentTeamIdStrict'],
            featureFlagLogic,
            ['featureFlags'],
        ],
    })),
    actions({
        setEmailEditorRef: (emailEditorRef: EditorRef | null) => ({ emailEditorRef }),
        onEmailEditorReady: true,
        setIsModalOpen: (isModalOpen: boolean) => ({ isModalOpen }),
        setIsSaveTemplateModalOpen: (isOpen: boolean) => ({ isOpen }),
        setLatestEditUnsaved: (unsaved: boolean) => ({ unsaved }),
        setIsTemplatePickerOpen: (isOpen: boolean) => ({ isOpen }),
        designUpdated: true,
        designLoaded: true,
        applyTemplate: (template: MessageTemplate) => ({ template }),
        closeWithConfirmation: true,
        flushPendingDesignEdit: true,
        clearCustomSender: true,
        setTemplatingEngine: (templating: 'hog' | 'liquid') => ({ templating }),
        saveAsTemplate: (name: string, description: string) => ({ name, description }),
        setActiveContentTab: (tab: 'visual' | 'plaintext') => ({ tab }),
        revealAdvancedField: (key: EmailMetaFieldKey) => ({ key }),
        hideAdvancedField: (key: EmailMetaFieldKey) => ({ key }),
        setEmailConversion: (conversion: EmailDocumentConversion | null) => ({ conversion }),
        runEmailConversion: true,
        setPrefersOldEmailEditor: (prefersOld: boolean) => ({ prefersOld }),
        clearConvertedEmailDocument: true,
        emailSwitched: true,
    }),
    reducers({
        // An old-editor email opened in the new editor. Nothing is saved until someone edits it.
        convertedEmailDocument: [
            null as EmailDocument | null,
            {
                setEmailConversion: (_, { conversion }) => conversion?.document ?? null,
                clearConvertedEmailDocument: () => null,
                setPrefersOldEmailEditor: () => null,
                emailSwitched: () => null,
            },
        ],
        emailConversion: [
            null as EmailDocumentConversion | null,
            {
                setEmailConversion: (_, { conversion }) => conversion,
                setPrefersOldEmailEditor: () => null,
                clearConvertedEmailDocument: () => null,
                emailSwitched: () => null,
            },
        ],
        // pinned: stored in people's browsers, renaming sends everyone who chose the old editor back to the new one
        prefersOldEmailEditor: [
            false,
            { persist: true, storageKey: 'workflows-email-prefers-old-editor' },
            { setPrefersOldEmailEditor: (_, { prefersOld }) => prefersOld },
        ],
        emailEditorRef: [
            null as EditorRef | null,
            {
                setEmailEditorRef: (_, { emailEditorRef }) => emailEditorRef,
                emailSwitched: () => null,
            },
        ],
        isEmailEditorReady: [
            false,
            {
                setIsModalOpen: () => false,
                onEmailEditorReady: () => true,
                emailSwitched: () => false,
            },
        ],
        isModalOpen: [
            false,
            {
                setIsModalOpen: (_, { isModalOpen }) => isModalOpen,
            },
        ],
        isSaveTemplateModalOpen: [
            false,
            {
                setIsSaveTemplateModalOpen: (_, { isOpen }) => isOpen,
                emailSwitched: () => false,
            },
        ],
        latestEditUnsaved: [
            false,
            {
                setLatestEditUnsaved: (_, { unsaved }) => unsaved,
                emailSwitched: () => false,
            },
        ],
        isTemplatePickerOpen: [
            false,
            {
                setIsTemplatePickerOpen: (_, { isOpen }) => isOpen,
                setIsModalOpen: (state, { isModalOpen }) => (isModalOpen ? state : false),
            },
        ],
        appliedTemplate: [
            null as MessageTemplate | null,
            {
                applyTemplate: (_, { template }) => template,
                emailSwitched: () => null,
            },
        ],
        templatingEngine: [
            'liquid' as 'hog' | 'liquid',
            {
                setTemplatingEngine: (_, { templating }) => {
                    return templating
                },
                emailSwitched: () => 'liquid',
            },
        ],
        revealedAdvancedFields: [
            [] as EmailMetaFieldKey[],
            {
                revealAdvancedField: (state: EmailMetaFieldKey[], { key }: { key: EmailMetaFieldKey }) =>
                    state.includes(key) ? state : [...state, key],
                hideAdvancedField: (state: EmailMetaFieldKey[], { key }: { key: EmailMetaFieldKey }) =>
                    state.filter((k) => k !== key),
                emailSwitched: () => [],
            },
        ],
        activeContentTab: [
            'visual' as 'visual' | 'plaintext',
            {
                setActiveContentTab: (_, { tab }) => tab,
                applyTemplate: (_, { template }) => {
                    const hasHtml = !!template.content.email.html
                    return hasHtml ? 'visual' : 'plaintext'
                },
            },
        ],
    }),

    loaders(({ values }) => ({
        templates: [
            [] as MessageTemplateApi[],
            {
                loadTemplates: async () => {
                    // The editor only asks whether any template exists; the picker loads its own pages.
                    const response = await messagingTemplatesList(String(values.currentTeamIdStrict), {
                        basic: true,
                        limit: 1,
                    })
                    return response.results
                },
            },
        ],
        personPropertyDefinitions: [
            [] as PropertyDefinition[],
            {
                loadPersonPropertyDefinitions: async () => {
                    const response = await api.propertyDefinitions.list({
                        type: PropertyDefinitionType.Person,
                        limit: 1000, // Get a large number of person properties
                    })
                    return response.results
                },
            },
        ],
    })),

    selectors({
        logicProps: [() => [(_, props) => props], (props: EmailTemplaterLogicProps) => props],
        mergeTags: [
            (s) => [
                s.personPropertyDefinitions,
                (_, props: EmailTemplaterLogicProps) => props.type,
                (_, props: EmailTemplaterLogicProps) => props.variables,
            ],
            (
                personPropertyDefinitions: PropertyDefinition[],
                type: EmailTemplaterType,
                variables: Record<string, any> | undefined
            ): UnlayerMergeTags => buildMergeTags(personPropertyDefinitions, type, variables),
        ],
        unlayerEditorProjectId: [
            (s) => [s.preflight],
            (preflight: PreflightStatus | null) => {
                if (preflight?.realm === Realm.Cloud || preflight?.is_debug) {
                    return 275430
                }
            },
        ],
        emailMediaLibraryEnabled: [
            (s) => [(_, props: EmailTemplaterLogicProps) => props.type, s.unlayerEditorProjectId],
            (type: EmailTemplaterType, unlayerEditorProjectId: number | undefined) =>
                // The Uploads tab needs a paid Unlayer project, and only the native editor loads one.
                type !== 'email' && !!unlayerEditorProjectId,
        ],
        unlayerEditorUser: [
            (s) => [s.emailMediaLibraryEnabled, s.currentProjectId],
            (emailMediaLibraryEnabled: boolean, currentProjectId: number | string): { id: string } | undefined =>
                // Unlayer hides the Uploads tab until it can identify the end user. The library is
                // shared by the whole project, so the project is the user it sees.
                emailMediaLibraryEnabled ? { id: `project-${currentProjectId}` } : undefined,
        ],
        documentEditorOffered: [
            (s) => [s.featureFlags],
            (featureFlags: Record<string, any>): boolean =>
                !!featureFlags[FEATURE_FLAGS.WORKFLOWS_EMAIL_DOCUMENT_EDITOR],
        ],
        emailVariableSyntax: [
            () => [(_, props: EmailTemplaterLogicProps) => props.type],
            (type: EmailTemplaterType): EmailVariableSyntax => (type === 'email' ? 'hog' : 'liquid'),
        ],
        needsEmailConversion: [
            (s) => [
                s.documentEditorOffered,
                s.prefersOldEmailEditor,
                (_, props: EmailTemplaterLogicProps) => props.value,
            ],
            (
                documentEditorOffered: boolean,
                prefersOldEmailEditor: boolean,
                value: EmailTemplate | null | undefined
            ): boolean =>
                documentEditorOffered &&
                !prefersOldEmailEditor &&
                !isBlankEmail(value) &&
                !isUntouchedNewTemplate(value) &&
                !emailDocumentFromValue(value).document,
        ],
        // Holds the old editor back until the conversion has decided which editor this email opens in.
        emailConversionPending: [
            (s) => [s.needsEmailConversion, s.emailConversion],
            (needsEmailConversion: boolean, emailConversion: EmailDocumentConversion | null): boolean =>
                needsEmailConversion && !emailConversion,
        ],
        usesDocumentEditor: [
            (s) => [
                s.documentEditorOffered,
                s.prefersOldEmailEditor,
                s.convertedEmailDocument,
                (_, props: EmailTemplaterLogicProps) => props.value,
            ],
            (
                documentEditorOffered: boolean,
                prefersOldEmailEditor: boolean,
                convertedEmailDocument: EmailDocument | null,
                value: EmailTemplate | null | undefined
            ): boolean =>
                documentEditorOffered &&
                !prefersOldEmailEditor &&
                (!!convertedEmailDocument ||
                    isBlankEmail(value) ||
                    isUntouchedNewTemplate(value) ||
                    !!emailDocumentFromValue(value).document),
        ],
        documentEditorInitialDoc: [
            (s) => [s.convertedEmailDocument, (_, props: EmailTemplaterLogicProps) => props.value],
            (
                convertedEmailDocument: EmailDocument | null,
                value: EmailTemplate | null | undefined
            ): Record<string, any> =>
                convertedEmailDocument?.doc ?? (isUntouchedNewTemplate(value) ? starterEmailDoc() : emptyEmailDoc()),
        ],
        visibleFields: [
            (s) => [(_, props: EmailTemplaterLogicProps) => props.type, s.revealedAdvancedFields],
            (type: EmailTemplaterType, revealedAdvancedFields: EmailMetaFieldKey[]): EmailMetaField[] =>
                EMAIL_TYPE_SUPPORTED_FIELDS[type].filter(
                    (field) => !field.isAdvancedField || revealedAdvancedFields.includes(field.key)
                ),
        ],
        hiddenAdvancedFields: [
            (s) => [(_, props: EmailTemplaterLogicProps) => props.type, s.visibleFields],
            (type: EmailTemplaterType, visibleFields: EmailMetaField[]): EmailMetaField[] =>
                EMAIL_TYPE_SUPPORTED_FIELDS[type].filter((f) => f.isAdvancedField && !visibleFields.includes(f)),
        ],
    }),

    forms(({ actions, values, props, cache }) => ({
        emailTemplate: {
            defaults: props.defaultValue as EmailTemplate,
            submit: async (formValues: EmailTemplate | undefined) => {
                if (!formValues) {
                    return
                }

                // The new editor keeps the html and the typed plain text side by side, so its save goes on below.
                // Text typed in the plain text tab stays the email's own, whichever tab the save happens on.
                const keepsHtml = newEditorKeepsHtml(values, formValues.text !== props.value?.text)
                if (values.activeContentTab === 'plaintext' && !keepsHtml) {
                    const finalValues: EmailTemplate = {
                        ...formValues,
                        html: '',
                    }
                    props.onChange(finalValues)
                    actions.setIsModalOpen(false)
                    return
                }

                const editor = values.emailEditorRef?.editor
                if (!editor || !values.isEmailEditorReady) {
                    return
                }

                const openEmail = { ...props }
                const designBeforeExport = cache.lastEditorDesign
                const [htmlData, textData]: [{ html: string; design: JSONTemplate }, { text: string }] =
                    await Promise.all([
                        exportEditorHtml(editor),
                        new Promise<any>((res) => editor.exportPlainText(res)),
                    ])
                if (props.emailKey !== openEmail.emailKey) {
                    openEmail.onChange(
                        objectsEqual(htmlData.design, designBeforeExport)
                            ? { ...formValues }
                            : emailWithEdit(openEmail, formValues, htmlData, textData)
                    )
                    return
                }

                // A save with no canvas edits keeps the stored html/text/design byte-identical
                // instead of replacing them with the editor's re-render - the export wraps raw
                // html emails in Unlayer chrome, so an unconditional overwrite would silently
                // change what recipients receive on a no-op save. Meta field edits still apply.
                if (objectsEqual(htmlData.design, cache.lastEditorDesign)) {
                    props.onChange({ ...formValues })
                    actions.setIsModalOpen(false)
                    return
                }

                cache.lastEditorDesign = htmlData.design
                const edit = emailWithEdit(props, formValues, htmlData, textData)
                cache.lastSentDesign = edit.design
                props.onChange(edit)
                actions.setIsModalOpen(false)
            },
        },
    })),

    listeners(({ props, values, actions, asyncActions, cache }) => ({
        // Person properties load after the editor starts, and the editor only reads its options once.
        loadPersonPropertyDefinitionsSuccess: () => {
            const mergeTags = buildMergeTags(values.personPropertyDefinitions, props.type, props.variables)
            if (values.isEmailEditorReady && !objectsEqual(mergeTags, cache.lastMergeTags)) {
                cache.lastMergeTags = mergeTags
                values.emailEditorRef?.editor?.setMergeTags?.(mergeTags)
            }
        },
        runEmailConversion: async () => {
            const value = props.value
            if (!values.needsEmailConversion || !value) {
                return
            }
            // A closed modal only shows the html preview, so the conversion waits until the editor opens.
            if (props.layout !== 'inline' && !values.isModalOpen) {
                return
            }
            const html = htmlAsSent(props.type, value.html ?? '')
            if (values.emailConversion && cache.lastConvertedHtml === html) {
                return
            }
            cache.lastConvertedHtml = html
            const { emailKey } = props
            let conversion: EmailDocumentConversion
            try {
                const { unlayerToEmailDocument } =
                    await import('products/workflows/frontend/EmailDocumentEditor/unlayerToEmailDocument')
                conversion = unlayerToEmailDocument(
                    editorDesignForEmail({ ...value, html }),
                    html,
                    plainTextFromOutside(value)
                )
            } catch (error) {
                posthog.captureException(error)
                conversion = { document: null, unsupported: ['a design this editor can’t read'], notKept: [] }
            }
            if (props.emailKey !== emailKey) {
                return
            }
            // pinned: analytics event name and properties, renaming breaks dashboards
            posthog.capture('email editor conversion attempted', {
                email_type: props.type,
                convertible: !!conversion.document,
                unsupported: conversion.unsupported,
                not_kept: conversion.notKept,
                kept_as_html: conversion.keptAsHtml ?? [],
            })
            actions.setEmailConversion(conversion)
            // The email changed elsewhere while the new editor is open, so the canvas has to follow it.
            if (conversion.document && values.isEmailEditorReady && !cache.pendingDesignEdit) {
                values.emailEditorRef?.editor?.loadDocument?.(conversion.document.doc)
            }
        },
        // Flags can arrive after the editor mounts, and an old-editor email then waits on a conversion.
        [featureFlagLogic.actionTypes.setFeatureFlags]: () => {
            actions.runEmailConversion()
        },
        setPrefersOldEmailEditor: ({ prefersOld }) => {
            cache.lastConvertedHtml = undefined
            if (!prefersOld) {
                actions.runEmailConversion()
            }
        },
        onEmailEditorReady: () => {
            const editor = values.emailEditorRef?.editor
            if (editor && values.emailMediaLibraryEnabled) {
                registerEmailMediaLibrary(editor, String(values.currentProjectId))
            }
            // Listeners must attach before loadDesign so the initial design:loaded is heard and
            // rebaselines - otherwise the load echo is indistinguishable from a user edit.
            if (props.layout === 'inline' || props.liveChanges) {
                values.emailEditorRef?.editor?.addEventListener('design:updated', () => actions.designUpdated())
            }
            // Both layouts rebaseline on load: the modal submit compares its export against the
            // baseline to tell a no-op save from a real edit.
            values.emailEditorRef?.editor?.addEventListener('design:loaded', () => actions.designLoaded())
            // The editor read its merge tags when it started, so any added since then are pushed in.
            cache.lastMergeTags = buildMergeTags(values.personPropertyDefinitions, props.type, props.variables)
            values.emailEditorRef?.editor?.setMergeTags?.(cache.lastMergeTags)
            const design = props.value ? editorDesignForEmail(props.value) : null
            // The new editor already holds this email's document, or its starter. The sample's old design isn't for it.
            const newEditorHasIt =
                values.usesDocumentEditor && !!props.value && !emailDocumentFromValue(props.value).document
            cache.baselineConfirmedBy = null
            if (design && !newEditorHasIt) {
                cache.lastEditorDesign = design
                values.emailEditorRef?.editor?.loadDesign(design)
            }
            // Measures later edits against the converted document, so saving without editing keeps the stored email.
            if (values.convertedEmailDocument) {
                actions.designLoaded()
            }
        },

        designLoaded: async (_, breakpoint) => {
            // Re-baseline off the editor's own normalized export: unlayer rewrites loaded JSON
            // (defaults, ids), so comparing raw stored designs against later exports would flag
            // every load echo as an edit and falsely dirty the parent form.
            const editor = values.emailEditorRef?.editor
            if (!editor) {
                return
            }
            // A plain text edit used to clear the html. Such an email keeps its text when the canvas is edited again.
            const templateApplied = cache.templateApplied
            cache.templateApplied = false
            if (!templateApplied && values.usesDocumentEditor && props.value?.text?.trim() && !props.value?.html) {
                editor.keepOwnPlainText?.({ quietly: true })
            }
            const htmlData: { design: JSONTemplate } = await exportEditorHtml(editor)
            breakpoint()
            if (values.emailEditorRef?.editor !== editor) {
                return
            }
            cache.lastEditorDesign = htmlData.design
            cache.baselineConfirmedBy = editor
        },

        designUpdated: async (_, breakpoint) => {
            // A programmatic loadDesign fires design:updated too; the debounce lets designLoaded
            // rebaseline first, and the equality check below then filters the echo. A genuine user
            // edit differs from the baseline, so it always propagates - even right after a load.
            // While this is pending, the canvas may hold an edit the parent hasn't seen yet, so
            // propsChanged must not load an external design over it (the flag below guards that).
            cache.pendingDesignEdit = true
            cache.designEdits = (cache.designEdits ?? 0) + 1
            await breakpoint(500)
            if (!cache.pendingDesignEdit) {
                return
            }

            const editor = values.emailEditorRef?.editor
            if (!editor || !values.isEmailEditorReady) {
                cache.pendingDesignEdit = false
                // A failed edit went with its editor, so there is nothing left to retry.
                actions.setLatestEditUnsaved(false)
                return
            }

            const openEmail = { ...props }
            const session: EditSession = cache.editSession
            const read = ++session.readsStarted
            const template = values.emailTemplate
            const designBeforeExport = cache.lastEditorDesign
            let htmlData: { html: string; design: JSONTemplate }
            let textData: { text: string }
            try {
                ;[htmlData, textData] = await Promise.all([
                    exportEditorHtml(editor),
                    new Promise<any>((res) => editor.exportPlainText(res)),
                ])
            } catch (error) {
                if (props.emailKey !== openEmail.emailKey) {
                    return
                }
                // The edit stays pending, so the next edit or a flush tries again.
                posthog.captureException(error)
                const unchanged = await designUnchanged(editor, cache.lastEditorDesign)
                breakpoint()
                if (props.emailKey !== openEmail.emailKey) {
                    return
                }
                if (unchanged) {
                    cache.pendingDesignEdit = false
                    actions.setLatestEditUnsaved(false)
                    return
                }
                if (!values.latestEditUnsaved) {
                    showEmailSaveFailed()
                }
                actions.setLatestEditUnsaved(true)
                return
            }
            breakpoint()
            if (props.emailKey !== openEmail.emailKey) {
                if (read > session.lastReadHandedOver && !objectsEqual(htmlData.design, designBeforeExport)) {
                    session.lastReadHandedOver = read
                    openEmail.onChange(emailWithEdit(openEmail, template, htmlData, textData))
                }
                return
            }
            if (read < session.lastReadHandedOver) {
                return
            }
            cache.pendingDesignEdit = false
            actions.setLatestEditUnsaved(false)
            session.lastReadHandedOver = read

            cache.baselineConfirmedBy = editor
            // Only real changes propagate - an export identical to the last known editor state is a
            // load echo, and pushing it would only mark the parent form dirty.
            if (objectsEqual(htmlData.design, cache.lastEditorDesign)) {
                return
            }
            cache.lastEditorDesign = htmlData.design
            // The user now owns the canvas: if an external editor later reverts to a design we once
            // pushed in, it must load again rather than be skipped as already applied.
            cache.lastLoadedExternalDesign = null
            const edit = emailWithEdit(props, values.emailTemplate, htmlData, textData)
            // A destination email saves its css escaped, so what comes back differs from the editor's own export.
            cache.lastSentDesign = edit.design
            props.onChange(edit)
        },

        setEmailTemplateValue: ({ name, value }) => {
            if (values.isModalOpen && !props.liveChanges) {
                // When open we only update on save
                return
            }

            if (name === 'html') {
                return
            }

            const key = Array.isArray(name) ? name[0] : name
            const plainTextEdit = key === 'text' && values.activeContentTab === 'plaintext'

            props.onChange({
                ...props.value,
                [key]: value,
                // In the old editor, plain-text authoring replaces the html body (the modal save does this too);
                // without it the stale html keeps winning over the text at send time.
                ...(plainTextEdit && !newEditorKeepsHtml(values, true) ? { html: '' } : {}),
            } as EmailTemplate)
        },

        setEmailTemplateValues: ({ values }) => {
            props.onChange({
                ...props.value,
                ...values,
            } as EmailTemplate)
        },

        clearCustomSender: () => {
            const from = { ...senderFrom(values.emailTemplate ?? {}), name: undefined, email: undefined }
            if (values.isModalOpen && !props.liveChanges) {
                // The modal keeps edits in the form until save.
                actions.setEmailTemplateValue('from', from)
                actions.setEmailTemplateValue('replyTo', '')
                return
            }
            // One update: two setEmailTemplateValue calls each merge into the same stale props.value, so the second undoes the first.
            actions.setEmailTemplateValues({ from, replyTo: '' })
        },

        setIsModalOpen: ({ isModalOpen }) => {
            if (isModalOpen) {
                actions.runEmailConversion()
            }
            if (isModalOpen && props.value) {
                // Plain text only when the email is genuinely text-only; a blank email starts visual.
                const plainTextOnly = !!props.value.text && !props.value.html && !props.value.design
                actions.setActiveContentTab(plainTextOnly ? 'plaintext' : 'visual')
            }
        },

        applyTemplate: ({ template }) => {
            // A transactional template's sender and reply-to belong to its own sends, so applying it keeps the
            // email's current ones.
            const { from: _from, replyTo: _replyTo, ...emailTemplateContent } = template.content.email
            // The values merge into the current email, so a body field the template omits is cleared to keep the
            // previous email's html or design from being sent.
            actions.setEmailTemplateValues({
                ...emailTemplateContent,
                html: emailTemplateContent.html ?? '',
                text: emailTemplateContent.text ?? '',
                design: emailTemplateContent.design ?? null,
            })

            const design = editorDesignForEmail(emailTemplateContent)
            if (values.isEmailEditorReady && design) {
                // The email it replaces may be text-only, which says nothing about the template's own text. The new
                // editor reports the load before loadDesign returns, so the flag only covers this load.
                cache.templateApplied = true
                cache.lastEditorDesign = design
                cache.baselineConfirmedBy = null
                values.emailEditorRef?.editor?.loadDesign(
                    design,
                    emailTemplateContent.html,
                    plainTextFromOutside(emailTemplateContent)
                )
                cache.templateApplied = false
            }
        },

        closeWithConfirmation: async () => {
            // With live changes there is nothing unsaved to discard; edits already propagated.
            if (values.emailTemplateChanged && !props.liveChanges) {
                LemonDialog.open({
                    title: 'Discard changes',
                    description: 'Are you sure you want to discard your changes?',
                    primaryButton: {
                        onClick: () => {
                            actions.resetEmailTemplate(props.value ?? undefined)
                            actions.setIsModalOpen(false)
                        },
                        children: 'Discard',
                    },
                    secondaryButton: {
                        children: 'Keep editing',
                    },
                })
                return
            }
            cache.flushFailed = false
            await asyncActions.flushPendingDesignEdit()
            // The edits stay in the open editor, so a failed save never closes it without a word.
            if (cache.flushFailed) {
                showEmailSaveFailed()
                return
            }
            actions.setIsModalOpen(false)
        },
        submitEmailTemplateFailure: ({ error }) => {
            if (error?.message === 'Validation Failed') {
                return
            }
            posthog.captureException(error)
            showEmailSaveFailed()
        },

        flushPendingDesignEdit: async () => {
            cache.editLost = false
            const editor = values.emailEditorRef?.editor
            // An inline editor commits edits as they happen too.
            const commitsLive = props.liveChanges || props.layout === 'inline'
            if (!editor) {
                actions.setLatestEditUnsaved(false)
                return
            }
            if (!commitsLive || !values.isEmailEditorReady) {
                return
            }
            // The old editor reports a typed edit up to a second late, so its canvas is read even when nothing is
            // pending, but only once this editor has confirmed its design: before that, a difference isn't an edit.
            let readCanvas = !values.usesDocumentEditor && cache.baselineConfirmedBy === editor
            while (readCanvas || cache.pendingDesignEdit) {
                readCanvas = false
                const editsBeforeExport = cache.designEdits
                const templateBeforeExport = values.emailTemplate
                const designBeforeExport = cache.lastEditorDesign
                const openEmail = { ...props }
                const session: EditSession = cache.editSession
                const read = ++session.readsStarted
                const isClosed = (): boolean => !!cache.unmounted || props.emailKey !== openEmail.emailKey
                let htmlData: { html: string; design: JSONTemplate }
                let textData: { text: string }
                try {
                    // An editor that stops answering would otherwise hold the save forever.
                    ;[htmlData, textData] = await withTimeout(
                        Promise.all([exportEditorHtml(editor), new Promise<any>((res) => editor.exportPlainText(res))]),
                        EDITOR_READ_TIMEOUT_MS
                    )
                } catch (error) {
                    if (isClosed()) {
                        // Its save is still waiting for this read, and would store the email without the edit.
                        cache.editLost = session === cache.editSession ? cache.pendingDesignEdit : session.editWaiting
                        return
                    }
                    posthog.captureException(error)
                    // With no edit reported, a canvas that can't be read counts as unchanged, so it never traps the email.
                    if (!cache.pendingDesignEdit && !values.latestEditUnsaved) {
                        return
                    }
                    if (
                        cache.designEdits === editsBeforeExport &&
                        (await designUnchanged(editor, cache.lastEditorDesign))
                    ) {
                        if (isClosed()) {
                            return
                        }
                        cache.pendingDesignEdit = false
                        actions.setLatestEditUnsaved(false)
                        return
                    }
                    if (isClosed()) {
                        cache.editLost = true
                        return
                    }
                    cache.flushFailed = true
                    actions.setLatestEditUnsaved(true)
                    return
                }
                // An editor that closed while it was read can't be read again, but its last edit still goes to the form.
                if (isClosed()) {
                    if (read > session.lastReadHandedOver && !objectsEqual(htmlData.design, designBeforeExport)) {
                        session.lastReadHandedOver = read
                        cache.flushedTemplate = emailWithEdit(openEmail, templateBeforeExport, htmlData, textData)
                        openEmail.onChange(cache.flushedTemplate)
                    }
                    return
                }
                if (cache.designEdits !== editsBeforeExport) {
                    continue
                }
                // A test send, Save and the edit debounce can read at once. A read that started before one already
                // handed over holds an older canvas, and would put the older email back.
                if (read < session.lastReadHandedOver) {
                    return
                }
                cache.pendingDesignEdit = false
                session.lastReadHandedOver = read
                actions.setLatestEditUnsaved(false)
                cache.baselineConfirmedBy = editor
                if (!objectsEqual(htmlData.design, cache.lastEditorDesign)) {
                    cache.lastEditorDesign = htmlData.design
                    cache.lastLoadedExternalDesign = null
                    const edit = emailWithEdit(props, values.emailTemplate, htmlData, textData)
                    cache.lastSentDesign = edit.design
                    // The form hands it back only on the next render, which is too late for a copy made right now.
                    cache.flushedTemplate = edit
                    props.onChange(edit)
                }
            }
        },

        saveAsTemplate: async ({ name, description }) => {
            const currentValues = values.emailTemplate
            const { emailKey } = props

            try {
                let emailContent: EmailTemplate

                const plainTextBesideHtml =
                    values.activeContentTab === 'plaintext' &&
                    newEditorKeepsHtml(values, currentValues.text !== props.value?.text)
                if (values.activeContentTab === 'plaintext' && !plainTextBesideHtml) {
                    emailContent = {
                        ...currentValues,
                        html: '',
                    }
                } else if (props.layout === 'inline' || props.liveChanges) {
                    // Edits reach the form as they happen, so the copy is the email a save would store. Reading the
                    // editor instead would write the text again and drop what was written by hand.
                    cache.flushFailed = false
                    cache.flushedTemplate = null
                    await asyncActions.flushPendingDesignEdit()
                    if (cache.flushFailed || cache.editLost) {
                        showEmailSaveFailed()
                        return
                    }
                    // Another email can open while this one is read.
                    emailContent =
                        cache.flushedTemplate ?? (props.emailKey === emailKey ? values.emailTemplate : currentValues)
                } else {
                    const editor = values.emailEditorRef?.editor
                    if (!editor || !values.isEmailEditorReady) {
                        lemonToast.error('Editor not ready')
                        return
                    }

                    const uneditedDesign = cache.baselineConfirmedBy === editor ? cache.lastEditorDesign : undefined
                    const [htmlData, textData]: [{ html: string; design: JSONTemplate }, { text: string }] =
                        await Promise.all([
                            exportEditorHtml(editor),
                            new Promise<any>((res) => editor.exportPlainText(res)),
                        ])

                    emailContent = objectsEqual(htmlData.design, uneditedDesign)
                        ? currentValues
                        : emailWithEdit(props, currentValues, htmlData, textData)
                }

                const templateData: Partial<MessageTemplate> = {
                    name,
                    description,
                    content: {
                        templating: values.templatingEngine,
                        email: emailContent,
                    },
                }

                await api.messaging.createTemplate(templateData)
                lemonToast.success('Template saved successfully')
                actions.loadTemplates()
                actions.setIsSaveTemplateModalOpen(false)
            } catch (error) {
                lemonToast.error('Failed to save template')
                console.error(error)
            }
        },
    })),

    actionToUrl(({ props }) => ({
        setIsModalOpen: ({ isModalOpen }) => {
            // Inline layouts render no editor container; leave their URLs untouched.
            if (props.layout === 'inline') {
                return undefined
            }
            const { pathname, searchParams, hashParams } = router.values.currentLocation
            // Already in sync (e.g. closed by the back button): pushing again would add a
            // duplicate history entry and break forward/back.
            if (isModalOpen === (searchParams[EMAIL_EDITOR_URL_PARAM] === EMAIL_EDITOR_URL_VALUE)) {
                return undefined
            }
            const next = { ...searchParams }
            if (isModalOpen) {
                next[EMAIL_EDITOR_URL_PARAM] = EMAIL_EDITOR_URL_VALUE
            } else {
                delete next[EMAIL_EDITOR_URL_PARAM]
            }
            // A push, not a replace: the browser back button closes the editor.
            return [pathname, next, hashParams]
        },
    })),

    urlToAction(({ actions, values, props }) => ({
        '*': (_, searchParams) => {
            if (props.layout === 'inline') {
                return
            }
            const shouldBeOpen = searchParams[EMAIL_EDITOR_URL_PARAM] === EMAIL_EDITOR_URL_VALUE
            if (shouldBeOpen === values.isModalOpen) {
                return
            }
            if (!shouldBeOpen && props.liveChanges) {
                // Browser back closes through here rather than the Done button; route it through
                // the same flush so a canvas edit still inside the design debounce isn't lost.
                // The URL already lacks the param, so the close's actionToUrl echo is a no-op.
                actions.closeWithConfirmation()
                return
            }
            actions.setIsModalOpen(shouldBeOpen)
        },
    })),

    propsChanged(({ actions, props, values, cache }, oldProps) => {
        // A transactional email's merge tags follow the variables it uses, so the open editor gets new ones.
        // Built from the new props here: a selector would still return its cached value until the store changes.
        const mergeTags = buildMergeTags(values.personPropertyDefinitions, props.type, props.variables)
        if (values.isEmailEditorReady && !objectsEqual(mergeTags, cache.lastMergeTags)) {
            cache.lastMergeTags = mergeTags
            values.emailEditorRef?.editor?.setMergeTags?.(mergeTags)
        }
        const switched = props.emailKey !== oldProps.emailKey
        if (switched) {
            cache.editSession.editWaiting = cache.pendingDesignEdit || values.latestEditUnsaved
            cache.editSession = newEditSession()
            cache.pendingDesignEdit = false
            cache.flushFailed = false
            cache.lastEditorDesign = undefined
            cache.lastSentDesign = undefined
            cache.lastConvertedHtml = undefined
            cache.lastLoadedExternalDesign = undefined
            cache.baselineConfirmedBy = null
            actions.emailSwitched()
            // A modal picks its tab when it opens.
            if (props.layout === 'inline') {
                actions.setActiveContentTab('visual')
            }
            if (!props.value) {
                actions.resetEmailTemplate(props.defaultValue ?? undefined)
            }
        }
        if (props.value && (switched || !objectsEqual(props.value, oldProps.value))) {
            // Once the conversion is in the saved design, the design decides which editor opens again.
            if (values.convertedEmailDocument && emailDocumentFromValue(props.value).document) {
                actions.clearConvertedEmailDocument()
            }
            actions.resetEmailTemplate(props.value)
            autoRevealAdvancedFields(actions, props)
            actions.runEmailConversion()

            // resetEmailTemplate refreshes the form fields, but the mounted Unlayer canvas only
            // loads a design on editor-ready or template-apply, so an externally changed design (an
            // AI assistant or another tab editing this email) must be pushed in here. Our own edits
            // round-trip back through the parent equal to the last export (or the last pushed
            // design) and are skipped. A local canvas edit whose debounce hasn't flushed yet wins
            // over the incoming design: its onChange is about to overwrite the same fields anyway.
            if (
                (props.layout === 'inline' || props.liveChanges) &&
                values.isEmailEditorReady &&
                !cache.pendingDesignEdit
            ) {
                const design = editorDesignForEmail(props.value)
                if (
                    design &&
                    !(values.usesDocumentEditor && !emailDocumentFromValue(props.value).document) &&
                    !objectsEqual(design, cache.lastEditorDesign) &&
                    !objectsEqual(design, cache.lastSentDesign) &&
                    !objectsEqual(design, cache.lastLoadedExternalDesign)
                ) {
                    // lastEditorDesign is set pre-load so the design:updated echo of this load is
                    // filtered; design:loaded then rebaselines it to the editor's normalized export.
                    // lastLoadedExternalDesign keeps the raw incoming form, which the normalized
                    // baseline no longer matches, so the same external design isn't reloaded when an
                    // unrelated field changes.
                    cache.lastLoadedExternalDesign = design
                    cache.lastEditorDesign = design
                    cache.baselineConfirmedBy = null
                    values.emailEditorRef?.editor?.loadDesign(design)
                }
            }
        }
    }),

    afterMount(({ actions, props, cache }) => {
        cache.unmounted = false
        cache.editSession = newEditSession()
        if (props.value) {
            actions.resetEmailTemplate(props.value)
            autoRevealAdvancedFields(actions, props)
        }

        // Deep links and refreshes reopen the editor; urlToAction only fires on navigation
        // after mount, so the initial URL is handled here.
        if (
            props.layout !== 'inline' &&
            router.values.searchParams[EMAIL_EDITOR_URL_PARAM] === EMAIL_EDITOR_URL_VALUE
        ) {
            actions.setIsModalOpen(true)
        }

        actions.loadTemplates()
        actions.loadPersonPropertyDefinitions()
        actions.runEmailConversion()
    }),

    beforeUnmount(({ props, values, cache }) => {
        cache.unmounted = true
        // An unmount while open (switching nodes, closing the step panel) skips the close action,
        // and the node URL sync preserves foreign search params - so strip ours here, or the next
        // email editor to mount would read the lingering param and auto-open.
        if (
            props.layout !== 'inline' &&
            values.isModalOpen &&
            router.values.searchParams[EMAIL_EDITOR_URL_PARAM] === EMAIL_EDITOR_URL_VALUE
        ) {
            const { pathname, searchParams, hashParams } = router.values.currentLocation
            const next = { ...searchParams }
            delete next[EMAIL_EDITOR_URL_PARAM]
            // A replace, not a push: teardown must not add history entries.
            router.actions.replace(pathname, next, hashParams)
        }
    }),
])

function escapeHTMLStringCurlies(htmlString: string): string {
    return mapHogCodeText(htmlString, (text) => text.replace(/{/g, '\\{'))
}

/** Rewrites the text of style and script elements and comments, the parts of a Hog template that aren't copy. */
function mapHogCodeText(htmlString: string, map: (text: string) => string): string {
    const parser = new DOMParser()
    const doc = parser.parseFromString(htmlString, 'text/html')

    function processNode(node: Node): void {
        if (node.nodeType === Node.ELEMENT_NODE) {
            const element = node as HTMLElement
            if (element.tagName === 'STYLE' || element.tagName === 'SCRIPT') {
                element.textContent = map(element.textContent || '')
            } else {
                Array.from(node.childNodes).forEach(processNode)
            }
        } else if (node.nodeType === Node.COMMENT_NODE) {
            const commentContent = (node as Comment).nodeValue || ''
            ;(node as Comment).nodeValue = map(commentContent)
        }
    }

    processNode(doc.head)
    processNode(doc.body)

    const serializer = new XMLSerializer()
    return serializer.serializeToString(doc)
}

/**
 * Runs a save once the open email editor has handed over its last edit. When that edit can't be read out of the
 * editor, the save would store an older email, so it doesn't run and the person is told.
 */
let emailSaveRunning = false

export async function saveWithLatestEmailEdit(save: () => void): Promise<void> {
    // The save button shows no spinner while the editor is read, so a second click must not save twice.
    if (emailSaveRunning) {
        return
    }
    emailSaveRunning = true
    try {
        if (await latestEmailEditSaved()) {
            save()
        }
    } finally {
        emailSaveRunning = false
    }
}

/** False, after telling the person, when the open email editor holds an edit that can't be read out yet. */
export async function latestEmailEditSaved(): Promise<boolean> {
    const templater = emailTemplaterLogic.findMounted()
    if (!templater) {
        return true
    }
    await templater.asyncActions.flushPendingDesignEdit()
    if (templater.cache.editLost) {
        showEmailSaveFailed(EMAIL_EDIT_LOST_MESSAGE)
        return false
    }
    if (!templater.isMounted()) {
        return true
    }
    if (templater.values.latestEditUnsaved) {
        showEmailSaveFailed()
        return false
    }
    return true
}

function showEmailSaveFailed(message: string = EMAIL_SAVE_FAILED_MESSAGE): void {
    lemonToast.error(message, { toastId: 'email-save-failed' })
}
