import { type CredentialNameRule, redactCredentials } from '@/lib/credential-redaction'
import { assignKey, isRecord } from '@/lib/plain-object'

const CREDENTIAL_NAMES = new Set(['pwd', 'auth', 'authorization', 'jwt', 'sig'])
const CREDENTIAL_FRAGMENTS = ['apikey', 'secret', 'password', 'passwd', 'credential', 'privatekey', 'signature']

// Token counts such as $ai_input_tokens end in "tokens", so only a name that ends in "token" is a credential.
const isRecordedCredentialName: CredentialNameRule = (name) =>
    CREDENTIAL_NAMES.has(name) || name.endsWith('token') || CREDENTIAL_FRAGMENTS.some((part) => name.includes(part))

// Redaction scans about 10 MB a second on the shared event loop, so one read scans at most this much text.
const MAX_SCANNED_CHARS = 1_000_000

// ponytail: text fills the budget in read order, so a huge input can crowd out the output. Share it per field if that matters.
function withinBudget(value: unknown, budget: { left: number }): unknown {
    if (typeof value === 'string') {
        if (value.length > budget.left) {
            return `[${value.length} characters omitted. Open it in PostHog to read them.]`
        }
        budget.left -= value.length
        return value
    }
    if (Array.isArray(value)) {
        return value.map((entry) => withinBudget(entry, budget))
    }
    if (isRecord(value)) {
        const kept: Record<string, unknown> = {}
        for (const [key, entry] of Object.entries(value)) {
            if (key.length <= budget.left) {
                budget.left -= key.length
                assignKey(kept, key, withinBudget(entry, budget))
            }
        }
        return kept
    }
    return value
}

/** Drops credentials from recorded text, which anyone sending events can write. Text past the scan budget is omitted. */
export function redactRecorded<T>(value: T): T {
    return redactCredentials(withinBudget(value, { left: MAX_SCANNED_CHARS }), isRecordedCredentialName) as T
}
