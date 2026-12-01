import { createHmac } from 'node:crypto'

import { CyclotronInvocationQueueParametersFetchStandardWebhooksType } from '~/cdp/schema/cyclotron'

import { HogFunctionType } from '../types'
import { resolveHogFunctionInputValue } from './hog-function-inputs'
import { overrideHeaders } from './override-headers'

const BASE64_SECRET_REGEX = /^[A-Za-z0-9+/]+={0,2}$/

const MIN_SECRET_KEY_BYTES = 24

export type ResolvedStandardWebhooksKey = { ok: true; key: Buffer } | { ok: false; error: string }

export type SignStandardWebhooksRequestArgs = {
    webhookId: string
    body?: string | null
    headers?: Record<string, string>
    key: Buffer
    now?: Date
}

export function resolveStandardWebhooksKey(
    params: Pick<CyclotronInvocationQueueParametersFetchStandardWebhooksType, 'secret_input'>,
    hogFunction: Pick<HogFunctionType, 'inputs' | 'encrypted_inputs'>
): ResolvedStandardWebhooksKey {
    const secret = resolveHogFunctionInputValue(hogFunction, params.secret_input)

    if (typeof secret !== 'string' || secret.length === 0) {
        return {
            ok: false,
            error: `Standard Webhooks signing failed: input ${params.secret_input} not found on hog function or not a string. Refusing to send an unsigned request.`,
        }
    }

    const encoded = secret.startsWith('whsec_') ? secret.slice('whsec_'.length) : secret

    if (!BASE64_SECRET_REGEX.test(encoded)) {
        return {
            ok: false,
            error: `Standard Webhooks signing failed: the signing secret is not valid base64. Provide the secret exactly as issued, with or without the whsec_ prefix.`,
        }
    }

    const key = Buffer.from(encoded, 'base64')

    if (key.length < MIN_SECRET_KEY_BYTES) {
        return {
            ok: false,
            error: `Standard Webhooks signing failed: the signing secret decodes to ${key.length} bytes, but the spec requires at least ${MIN_SECRET_KEY_BYTES}. Check that the whole secret was pasted.`,
        }
    }

    return { ok: true, key }
}

export function signStandardWebhooksRequest({
    webhookId,
    body,
    headers,
    key,
    now,
}: SignStandardWebhooksRequestArgs): Record<string, string> {
    const timestamp = String(Math.floor((now?.getTime() ?? Date.now()) / 1000))
    const signature = createHmac('sha256', key)
        .update(`${webhookId}.${timestamp}.${body ?? ''}`)
        .digest('base64')

    return overrideHeaders(headers ?? {}, {
        'webhook-id': webhookId,
        'webhook-timestamp': timestamp,
        'webhook-signature': `v1,${signature}`,
    })
}
