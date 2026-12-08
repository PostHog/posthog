import type { MessageTemplateApi, PushTemplateApi } from 'products/messaging/frontend/generated/api.schemas'

// Any Liquid output `{{ … }}` or tag `{% … %}`, and a `variables.<name>` or `variables['<name>']` reference inside one.
const VARIABLE_REFERENCE = /\bvariables(?:\.([A-Za-z_][A-Za-z0-9_]*)|\[\s*(['"])(.*?)\2\s*\])/g

export interface PushDraft {
    title: string
    body: string
    image: string
    link: string
    /** The custom data as the person typed it: a JSON object of string values. */
    data: string
    channels: number[]
}

// A send goes through at most this many apps. MAX_PUSH_CHANNELS in push-notification.service.ts must match.
const MAX_PUSH_CHANNELS = 10

export const EMPTY_PUSH_DRAFT: PushDraft = { title: '', body: '', image: '', link: '', data: '', channels: [] }

export function pushDraftFrom(push: PushTemplateApi | null | undefined): PushDraft {
    return {
        title: push?.title ?? '',
        body: push?.body ?? '',
        image: push?.image ?? '',
        link: push?.link ?? '',
        data: push?.data && Object.keys(push.data).length ? JSON.stringify(push.data, null, 2) : '',
        channels: push?.channels ?? [],
    }
}

/** Why the custom data can't be saved, or null. The data must be a JSON object whose values are strings. */
export function pushDataError(data: string): string | null {
    if (!data.trim()) {
        return null
    }
    let parsed: unknown
    try {
        parsed = JSON.parse(data)
    } catch {
        return 'Enter valid JSON, like {"order_id": "{{ variables.order_id }}"}.'
    }
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
        return 'Enter a JSON object of keys and values.'
    }
    if (Object.values(parsed).some((value) => typeof value !== 'string')) {
        return 'Each value must be a string, because Firebase only delivers string values.'
    }
    return null
}

/** Why the draft can't be published, or null. */
export function pushDraftError(draft: PushDraft): string | null {
    if (!draft.channels.length) {
        return 'Choose at least one app to send through'
    }
    if (new Set(draft.channels).size > MAX_PUSH_CHANNELS) {
        return `Choose at most ${MAX_PUSH_CHANNELS} apps to send through`
    }
    if (!draft.title.trim()) {
        return 'Add a title'
    }
    if (!draft.body.trim()) {
        return 'Add a message'
    }
    return pushDataError(draft.data)
}

export function pushContentFrom(draft: PushDraft): PushTemplateApi {
    return {
        title: draft.title,
        body: draft.body,
        image: draft.image.trim(),
        link: draft.link.trim(),
        data: draft.data.trim() ? (JSON.parse(draft.data) as Record<string, string>) : {},
        channels: draft.channels,
    }
}

/** Each `{{ ... }}` and `{% ... %}` in order. A scan, not a lazy regex, because the regex rescans the rest of the text
 * from every `{{` that never closes, and a saved template can hold thousands of them. */
function liquidExpressions(source: string): string[] {
    const expressions: string[] = []
    const next = { '{{': -1, '{%': -1 }
    // A kind is done once the rest of the text has no opening of it, or no closing for one.
    const done = { '{{': false, '{%': false }
    let position = 0
    while (position < source.length) {
        for (const open of ['{{', '{%'] as const) {
            if (!done[open] && next[open] < position) {
                next[open] = source.indexOf(open, position)
                done[open] = next[open] < 0
            }
        }
        const starts = (['{{', '{%'] as const).filter((open) => !done[open])
        if (starts.length === 0) {
            break
        }
        const open = starts.reduce((first, other) => (next[other] < next[first] ? other : first))
        const start = next[open]
        const end = source.indexOf(open === '{{' ? '}}' : '%}', start + 2)
        if (end < 0) {
            // Nothing after this point closes it, so no later opening of the same kind closes either.
            done[open] = true
            position = start + 1
            continue
        }
        expressions.push(source.slice(start, end + 2))
        position = end + 2
    }
    return expressions
}

/** The `message_data` keys a push reads, in the order they first appear. */
export function variablesInPush(draft: PushDraft): string[] {
    const source = [draft.title, draft.body, draft.image, draft.link, draft.data].join('\n')
    const expressions = liquidExpressions(source)
    return [
        ...new Set(
            expressions.flatMap((expression) =>
                [...expression.matchAll(VARIABLE_REFERENCE)].map((match) => match[1] ?? match[3])
            )
        ),
    ]
}

const text = (value: unknown): string => (value === null || value === undefined ? '' : String(value))

function compareBytes(a: string, b: string): number {
    const left = new TextEncoder().encode(a)
    const right = new TextEncoder().encode(b)
    for (let i = 0; i < Math.min(left.length, right.length); i++) {
        if (left[i] !== right[i]) {
            return left[i] - right[i]
        }
    }
    return left.length - right.length
}

/** Hash of the push template a person reviewed. The API compares it with the stored template under its lock, in
 * products/messaging/backend/services/push_digest.py, so both must change together. */
export async function pushDigest(template: MessageTemplateApi): Promise<string> {
    const push = (template.content as { push?: PushTemplateApi } | null | undefined)?.push
    // By bytes, because the two languages order other strings differently.
    const data = Object.entries(push?.data ?? {})
        .map(([key, value]): [string, string | null] => [key, value === null ? null : String(value)])
        .sort(([a], [b]) => compareBytes(a, b))
    const encoded = JSON.stringify([
        'push-1',
        template.id,
        text(template.name),
        text(template.type),
        template.sensitive === true,
        text(push?.title),
        text(push?.body),
        text(push?.link),
        text(push?.image),
        data,
        (push?.channels ?? []).map(String),
        text(template.transactional_hog_flow_id),
    ])
    const hash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(encoded))
    return Array.from(new Uint8Array(hash), (byte) => byte.toString(16).padStart(2, '0')).join('')
}
