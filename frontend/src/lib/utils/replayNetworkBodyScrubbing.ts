import type { CapturedNetworkRequest } from 'posthog-js'

// posthog-js scrubs captured request and response bodies only when no `maskCapturedNetworkRequestFn` is set, and it
// does not export that scrubbing. This mirrors `scrubPayloads` from its network config, so a mask the app sets keeps
// the same protection. Keep the two in step when upgrading posthog-js.
const LOGGER_PREFIX = '[SessionRecording]'
const PAYLOAD_CONTENT_DENY_LIST = [
    'password',
    'secret',
    'passwd',
    'api_key',
    'apikey',
    'auth',
    'credentials',
    'mysql_pwd',
    'privatekey',
    'private_key',
    'token',
]

const CARD_PATTERN =
    '(4[0-9]{12}(?:[0-9]{3})?)|(5[1-5][0-9]{14})|(6(?:011|5[0-9]{2})[0-9]{12})|(3[47][0-9]{13})|(3(?:0[0-5]|[68][0-9])[0-9]{11})|((?:2131|1800|35[0-9]{3})[0-9]{11})'
const CARD = new RegExp(`^(?:${CARD_PATTERN})$`)
const CARD_CANDIDATE = /(^|[^0-9A-Za-z_])([0-9][0-9 -]*[0-9])(?=$|[^0-9A-Za-z_])/g
const CARD_LENGTHS = [16, 15, 14, 13]
const SSN_CANDIDATE = /(^|[^0-9])((?!000|666)[0-9]{3}-?(?!00)[0-9]{2}-?(?!0000)[0-9]{4})(?=$|([^0-9]))/g
const IDENTIFIER_CHARACTER = /[0-9A-Za-z_]/

function passesLuhnCheck(value: string): boolean {
    let sum = 0
    let shouldDouble = false
    for (let i = value.length - 1; i >= 0; i--) {
        let digit = value.charCodeAt(i) - 48
        if (shouldDouble) {
            digit *= 2
            if (digit > 9) {
                digit -= 9
            }
        }
        sum += digit
        shouldDouble = !shouldDouble
    }
    return sum % 10 === 0
}

function containsCardNumber(value: string): boolean {
    for (const match of value.matchAll(CARD_CANDIDATE)) {
        const candidate = match[2].replace(/[- ]/g, '')
        for (let start = 0; start < candidate.length; start++) {
            for (const length of CARD_LENGTHS) {
                const possible = candidate.slice(start, start + length)
                if (possible.length === length && CARD.test(possible) && passesLuhnCheck(possible)) {
                    return true
                }
            }
        }
    }
    return false
}

function containsSocialSecurityNumber(value: string): boolean {
    for (const match of value.matchAll(SSN_CANDIDATE)) {
        const before = match[1]
        const after = match[3]
        if (!(before && after && IDENTIFIER_CHARACTER.test(before) && IDENTIFIER_CHARACTER.test(after))) {
            return true
        }
    }
    return false
}

function scrubBody(body: string | null | undefined, label: 'Request' | 'Response'): string | null | undefined {
    if (body === null || body === undefined) {
        return body
    }
    const trimmed = body.trim()
    let scrubbed = body
    if (containsCardNumber(trimmed) || containsSocialSecurityNumber(trimmed)) {
        scrubbed = `${LOGGER_PREFIX} ${label} body redacted`
    }
    for (const text of PAYLOAD_CONTENT_DENY_LIST) {
        if (scrubbed.length && scrubbed.includes(text)) {
            scrubbed = `${LOGGER_PREFIX} ${label} body redacted as might contain: ${text}`
        }
    }
    return scrubbed
}

export function scrubReplayNetworkBodies(request: CapturedNetworkRequest): CapturedNetworkRequest {
    return {
        ...request,
        requestBody: scrubBody(request.requestBody, 'Request'),
        responseBody: scrubBody(request.responseBody, 'Response'),
    }
}
