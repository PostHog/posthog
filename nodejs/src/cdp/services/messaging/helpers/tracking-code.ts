import crypto from 'node:crypto'
import { Counter } from 'prom-client'

import { CyclotronJobInvocationHogFunction } from '~/cdp/types'

const SIGNATURE_BYTES = 16

export const TRACKING_CODE_HEADER_NAME = 'X-PostHog-Tracking-Code'

export const MESSAGE_CREATED_HEADER_NAME = 'X-PostHog-Message-Created'

export const trackingCodeFormatCounter = new Counter({
    name: 'email_tracking_code_format_total',
    help: 'Count of email tracking codes parsed by signature format',
    labelNames: ['format', 'source'],
})

export const trackingCodeMintCounter = new Counter({
    name: 'email_tracking_code_mint_total',
    help: 'Count of email tracking codes minted by signature format (signed when a key is configured)',
    labelNames: ['format'],
})

function toBase64UrlSafe(input: string | Buffer): string {
    const b64 = Buffer.isBuffer(input) ? input.toString('base64') : Buffer.from(input, 'utf8').toString('base64')
    return b64.replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

function fromBase64UrlSafeBuffer(b64url: string): Buffer {
    let b64 = b64url.replace(/-/g, '+').replace(/_/g, '/')
    while (b64.length % 4) {
        b64 += '='
    }
    return Buffer.from(b64, 'base64')
}

function fromBase64UrlSafe(b64url: string): string {
    return fromBase64UrlSafeBuffer(b64url).toString('utf8')
}

export type TrackingInvocation = Pick<CyclotronJobInvocationHogFunction, 'functionId' | 'id' | 'teamId'> & {
    parentRunId?: string | null
    state?: { actionId?: string }
    distinctId?: string
    workflowVersion?: number
}

export type TrackingCodeFormat = 'signed' | 'unsigned'

function parseSigningKeys(encryptionSaltKeys: string): string[] {
    return (encryptionSaltKeys || '')
        .split(',')
        .map((key) => key.trim())
        .filter(Boolean)
}

export function hasEmailSigningKey(encryptionSaltKeys: string): boolean {
    return parseSigningKeys(encryptionSaltKeys).length > 0
}

export type ParsedTrackingCode = {
    functionId: string
    invocationId: string
    teamId: string
    actionId?: string
    parentRunId?: string
    isTest: boolean
    distinctId?: string
    workflowVersion?: number
    format: TrackingCodeFormat
}

const VERSIONED_PAYLOAD_MARKER = 'v2'

const EMIT_VERSIONED_PAYLOAD = true

const redirectSignaturePayload = (trackingCode: string, targetUrl: string): string =>
    JSON.stringify(['redirect', trackingCode, targetUrl])

const messageCreatedSignaturePayload = (messageId: string, createdMs: number): string =>
    JSON.stringify(['message-created', messageId, createdMs])

export class EmailTrackingCodeSigner {
    private signingKeys: string[]

    constructor(
        encryptionSaltKeys: string,
        private trackingUrl: string
    ) {
        this.signingKeys = parseSigningKeys(encryptionSaltKeys)
    }

    private signPayload(payload: string, key: string): string {
        const mac = crypto.createHmac('sha256', key).update(payload).digest().subarray(0, SIGNATURE_BYTES)
        return toBase64UrlSafe(mac)
    }

    private verifySignature(payload: string, signature: string): boolean {
        const expected = fromBase64UrlSafeBuffer(signature)
        if (expected.length !== SIGNATURE_BYTES) {
            return false
        }
        for (const key of this.signingKeys) {
            const candidate = crypto.createHmac('sha256', key).update(payload).digest().subarray(0, SIGNATURE_BYTES)
            if (crypto.timingSafeEqual(expected, candidate)) {
                return true
            }
        }
        return false
    }

    parse(encodedTrackingCode: string): ParsedTrackingCode | null {
        if (!encodedTrackingCode) {
            return null
        }

        let payloadB64 = encodedTrackingCode
        let format: TrackingCodeFormat = 'unsigned'

        const parts = encodedTrackingCode.split('.')
        if (parts.length > 1) {
            if (parts.length !== 2 || !this.verifySignature(parts[0], parts[1])) {
                return null
            }
            payloadB64 = parts[0]
            format = 'signed'
        }

        try {
            const decoded = fromBase64UrlSafe(payloadB64)
            const segments = decoded.split(':')
            const isVersioned = segments[0] === VERSIONED_PAYLOAD_MARKER
            const fields = isVersioned ? segments.slice(1) : segments
            const [functionId, invocationId, teamId, actionId, parentRunId, isTest] = fields
            const distinctIdParts = fields.slice(isVersioned ? 7 : 6)
            if (!functionId || !invocationId) {
                return null
            }
            const workflowVersion = isVersioned && format === 'signed' ? Number.parseInt(fields[6], 10) : Number.NaN
            return {
                functionId,
                invocationId,
                teamId,
                actionId: actionId || undefined,
                parentRunId: parentRunId || undefined,
                isTest: isTest === '1',
                workflowVersion:
                    Number.isInteger(workflowVersion) && workflowVersion >= 1 ? workflowVersion : undefined,
                distinctId:
                    format === 'signed' && distinctIdParts.length > 0
                        ? distinctIdParts.join(':') || undefined
                        : undefined,
                format,
            }
        } catch {
            return null
        }
    }

    generate(invocation: TrackingInvocation, isTest = false, emitVersionedPayload = EMIT_VERSIONED_PAYLOAD): string {
        const actionId = invocation.state?.actionId ?? ''
        const parentRunId = invocation.parentRunId ?? ''
        const distinctId = invocation.distinctId ?? ''
        const workflowVersion = typeof invocation.workflowVersion === 'number' ? String(invocation.workflowVersion) : ''
        const fields = [
            invocation.functionId,
            invocation.id,
            invocation.teamId,
            actionId,
            parentRunId,
            isTest ? '1' : '',
        ]
        const payload = toBase64UrlSafe(
            emitVersionedPayload
                ? [VERSIONED_PAYLOAD_MARKER, ...fields, workflowVersion, distinctId].join(':')
                : [...fields, distinctId].join(':')
        )
        if (this.signingKeys.length === 0) {
            trackingCodeMintCounter.inc({ format: 'unsigned' })
            throw new Error(
                'Cannot mint email tracking code: no signing key configured (ENCRYPTION_SALT_KEYS is empty)'
            )
        }
        trackingCodeMintCounter.inc({ format: 'signed' })
        return `${payload}.${this.signPayload(payload, this.signingKeys[0])}`
    }

    generateShort(invocation: TrackingInvocation): string {
        const actionId = invocation.state?.actionId ?? ''
        const parentRunId = invocation.parentRunId ?? ''
        return toBase64UrlSafe(
            `${invocation.functionId}:${invocation.id}:${invocation.teamId}:${actionId}:${parentRunId}`
        )
    }

    pixelUrl(invocation: TrackingInvocation, isTest = false): string {
        return `${this.trackingUrl}/public/m/pixel?ph_id=${this.generate(invocation, isTest)}`
    }

    redirectUrl(invocation: TrackingInvocation, targetUrl: string, isTest = false): string {
        const trackingCode = this.generate(invocation, isTest)
        const signature = this.signPayload(redirectSignaturePayload(trackingCode, targetUrl), this.signingKeys[0])
        return `${this.trackingUrl}/public/m/redirect?ph_id=${trackingCode}&ph_sig=${signature}&target=${encodeURIComponent(targetUrl)}`
    }

    messageCreatedHeaderValue(messageId: string, createdMs: number): string {
        return `${createdMs}.${this.signPayload(messageCreatedSignaturePayload(messageId, createdMs), this.signingKeys[0])}`
    }

    verifyMessageCreatedHeaderValue(messageId: string, value: string | undefined): number | undefined {
        const [time, signature, ...rest] = (value ?? '').split('.')
        if (!signature || rest.length > 0 || !/^\d{1,16}$/.test(time)) {
            return undefined
        }
        const createdMs = Number(time)
        return Number.isSafeInteger(createdMs) &&
            this.verifySignature(messageCreatedSignaturePayload(messageId, createdMs), signature)
            ? createdMs
            : undefined
    }

    verifyRedirectTarget(trackingCode: string, targetUrl: string, signature: string): boolean {
        return this.verifySignature(redirectSignaturePayload(trackingCode, targetUrl), signature)
    }
}
