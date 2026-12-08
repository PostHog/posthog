import type { Schemas } from '@/api/generated'
import { PostHogApiError, PostHogPermissionError, ToolInputValidationError } from '@/lib/errors'
import { pushDigest } from '@/lib/push-digest'
import { quoteUntrusted } from '@/lib/quote-untrusted'
import { describeLinkTarget, describeVariables } from '@/lib/untrusted-link'
import type { ConfirmedActionPreviewLoader } from '@/tools/confirmed-action-runtime'
import type { Context } from '@/tools/types'

const MAX_NAME_CHARACTERS = 100
const MAX_TITLE_CHARACTERS = 200
const MAX_BODY_CHARACTERS = 500
const MAX_LINK_CHARACTERS = 500
const MAX_DATA_CHARACTERS = 200
const MAX_DATA_KEYS = 50

const CHANNEL_KINDS: Record<string, string> = { firebase: 'Firebase', apns: 'Apple (APNs)' }

function show(value: unknown, maxCharacters: number): string {
    if (typeof value !== 'string' || value === '') {
        return '(empty)'
    }
    return quoteUntrusted(value, maxCharacters)
}

function showFilled(value: unknown, maxCharacters: number): string {
    return show(value, maxCharacters) + (typeof value === 'string' ? describeVariables(value) : '')
}

function showLink(value: unknown): string {
    if (typeof value !== 'string' || value === '') {
        return '(none)'
    }
    return showFilled(value, MAX_LINK_CHARACTERS) + describeLinkTarget(value)
}

// The app reads these from the data, so a template can set them there too. Link and Image win when they are not empty.
const DATA_KEY_NOTES = new Map([
    ['link', ' [where a tap goes when Link is empty]'],
    ['image_url', ' [the image on iOS when Image is empty]'],
])

// Looser than a URL, because URL parsers also accept one slash, a backslash or none.
const LINK_LIKE = /^\s*(?:https?:|[a-z][a-z0-9+.-]*:[/\\])/i

function describeData(data: Record<string, unknown>): string[] {
    const keys = Object.keys(data).sort((a, b) => Number(DATA_KEY_NOTES.has(b)) - Number(DATA_KEY_NOTES.has(a)))
    if (keys.length === 0) {
        return ['Data: (none)']
    }
    const lines = keys.slice(0, MAX_DATA_KEYS).map((key) => {
        const value = typeof data[key] === 'string' ? data[key] : JSON.stringify(data[key])
        const note = DATA_KEY_NOTES.get(key) ?? ''
        const target = describeLinkTarget(value)
        const isLink = !!note || target.startsWith(' [host') || LINK_LIKE.test(value.replace(/[\t\n\r]/g, ''))
        return `Data ${quoteUntrusted(key, MAX_NAME_CHARACTERS)}: ${showFilled(value, MAX_DATA_CHARACTERS)}${value && isLink ? target : ''}${note}`
    })
    const hidden = keys.length - lines.length
    return hidden > 0 ? [...lines, `Data: [cut: ${hidden} more keys]`] : lines
}

function length(value: unknown): number {
    return typeof value === 'string' ? Array.from(value).length : 0
}

// A field cut short in the preview could hide what a send does, such as where a long link really leads.
function cutFields(push: NonNullable<Schemas.MessageTemplate['content']>['push']): string[] {
    const data = push?.data ?? {}
    const keys = Object.keys(data)
    return [
        length(push?.title) > MAX_TITLE_CHARACTERS ? 'title' : null,
        length(push?.body) > MAX_BODY_CHARACTERS ? 'body' : null,
        length(push?.link) > MAX_LINK_CHARACTERS ? 'link' : null,
        length(push?.image) > MAX_LINK_CHARACTERS ? 'image' : null,
        keys.length > MAX_DATA_KEYS ||
        keys.some(
            (key) =>
                length(key) > MAX_NAME_CHARACTERS ||
                length(typeof data[key] === 'string' ? data[key] : JSON.stringify(data[key])) > MAX_DATA_CHARACTERS
        )
            ? 'data'
            : null,
    ].filter((field): field is string => field !== null)
}

async function describeSending(context: Context, projectId: string, workflowId: string): Promise<string> {
    try {
        await context.api.request({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(projectId)}/hog_flows/${encodeURIComponent(workflowId)}/`,
        })
        return 'Already sendable: its workflow sends it, and can hold settings that are not shown here.'
    } catch (error) {
        if (error instanceof PostHogApiError && error.status === 404) {
            return 'Sendable again: its workflow was deleted, so confirming creates a new one and sending starts again.'
        }
        if (error instanceof PostHogPermissionError) {
            return 'Already sendable: its workflow sends it, and can hold settings that are not shown here.'
        }
        throw error
    }
}

async function describeChannel(context: Context, projectId: string, id: number): Promise<string> {
    try {
        const integration = await context.api.request<{ kind?: string; display_name?: string | null }>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(projectId)}/integrations/${encodeURIComponent(String(id))}/`,
        })
        const kind = CHANNEL_KINDS[integration.kind ?? ''] ?? 'not a push channel'
        return `${kind} ${show(integration.display_name, MAX_NAME_CHARACTERS)} (ID ${id})`
    } catch (error) {
        if (error instanceof PostHogApiError && error.status === 404) {
            return `not found in this project (ID ${id})`
        }
        if (error instanceof PostHogPermissionError) {
            return `name not readable with this connection (ID ${id})`
        }
        throw error
    }
}

const previewPushTemplate: ConfirmedActionPreviewLoader<{ id: string }> = async (context, params, scope) => {
    const projectId = scope.projectId!
    const template = await context.api.request<Schemas.MessageTemplate>({
        method: 'GET',
        path: `/api/projects/${encodeURIComponent(projectId)}/messaging_templates/${encodeURIComponent(params.id)}/`,
    })
    if (template.id?.toLowerCase() !== params.id.toLowerCase()) {
        throw new ToolInputValidationError('This is not a template ID.')
    }
    if (template.type !== 'push') {
        throw new ToolInputValidationError('This is not a push template.')
    }
    const push = template.content?.push
    const cut = cutFields(push)
    if (cut.length) {
        throw new ToolInputValidationError(
            `This push is too long to show here in full (${cut.join(', ')}). Review it in the PostHog editor and make it sendable there.`
        )
    }
    const sending = template.transactional_hog_flow_id
        ? await describeSending(context, projectId, template.transactional_hog_flow_id)
        : null
    const channelIds = [...new Set(push?.channels ?? [])]
    const channels = await Promise.all(channelIds.map((id) => describeChannel(context, projectId, id)))
    const lines = [
        `Project ID: ${projectId}`,
        `Template ID: ${template.id}`,
        `Name: ${show(template.name, MAX_NAME_CHARACTERS)}`,
        `Title: ${showFilled(push?.title, MAX_TITLE_CHARACTERS)}`,
        `Body: ${showFilled(push?.body, MAX_BODY_CHARACTERS)}`,
        `Link: ${showLink(push?.link)}`,
        `Image: ${showLink(push?.image)}`,
        ...describeData(push?.data ?? {}),
        ...(channels.length ? channels.map((channel) => `Channel: ${channel}`) : ['Channel: (none)']),
        template.sensitive === true
            ? 'Sensitive: yes, PostHog keeps no copy of the values each send passes in. The text shown here is stored as is'
            : "Sensitive: no, PostHog keeps each send's title, body and image, and shows them in the push log",
        ...(sending ? [sending] : []),
    ]
    return {
        text: ['```text', ...lines, '```'].join('\n'),
        // The API can't see which channel names this connection could read, so they are compared here only.
        fingerprint: JSON.stringify([pushDigest(template), channels]),
        digest: pushDigest(template),
    }
}

export default previewPushTemplate
