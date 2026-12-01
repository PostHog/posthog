export type IntegrationReference = string

export type IntegrationIdInput = number | string

const LEGACY_ID_PATTERN = /^(0|[1-9][0-9]*)$/
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/

export function toIntegrationReference(value: unknown): IntegrationReference | null {
    if (typeof value === 'number') {
        return Number.isSafeInteger(value) && value >= 0 ? String(value) : null
    }
    if (typeof value === 'string' && (LEGACY_ID_PATTERN.test(value) || UUID_PATTERN.test(value))) {
        return value
    }
    return null
}

export function legacyIdOfReference(reference: IntegrationReference): number | null {
    if (!LEGACY_ID_PATTERN.test(reference)) {
        return null
    }
    const legacyId = Number(reference)
    return Number.isSafeInteger(legacyId) ? legacyId : null
}
