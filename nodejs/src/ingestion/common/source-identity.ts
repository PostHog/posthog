import { Message, MessageHeader } from 'node-rdkafka'

export const SOURCE_ID_HEADER = 'source_id'
const REDIRECT_STEP_HEADER = 'redirect-step'
const SOURCE_ID_VERSION = 'v1'
const OPAQUE_PART = /^[A-Za-z0-9._-]+$/
const SOURCE_ID_PATTERN = /^v1:([A-Za-z0-9._-]{1,128}):([A-Za-z0-9._-]{1,249}):(\d+):(\d+)$/
const MAX_SOURCE_ID_LENGTH = 512

export interface DeriveSourceIdInput {
    generation: string
    topic: string
    partition: number
    offset: number
}

export function normalizeSourceIdentityGeneration(generation: string | null | undefined): string | null {
    if (!generation) {
        return null
    }
    const normalized = generation.trim()
    if (!normalized || normalized.length > 128 || !OPAQUE_PART.test(normalized)) {
        return null
    }
    return normalized
}

export function validateSourceIdentityGeneration(generation: string | null | undefined): string | null {
    if (generation === undefined || generation === null || generation === '') {
        return null
    }
    const normalized = normalizeSourceIdentityGeneration(generation)
    if (!normalized) {
        throw new Error(
            'Invalid source identity generation: expected 1-128 characters using A-Z, a-z, 0-9, ".", "_", or "-"'
        )
    }
    return normalized
}

export function deriveSourceId(input: DeriveSourceIdInput): string | null {
    const generation = normalizeSourceIdentityGeneration(input.generation)
    if (
        !generation ||
        typeof input.topic !== 'string' ||
        !OPAQUE_PART.test(input.topic) ||
        input.topic.length > 249 ||
        !Number.isSafeInteger(input.partition) ||
        input.partition < 0 ||
        !Number.isSafeInteger(input.offset) ||
        input.offset < 0
    ) {
        return null
    }

    const sourceId = `${SOURCE_ID_VERSION}:${generation}:${input.topic}:${input.partition}:${input.offset}`
    return sourceId.length <= MAX_SOURCE_ID_LENGTH ? sourceId : null
}

function headerValueToString(value: unknown): string | null {
    if (value === undefined || value === null) {
        return null
    }
    if (typeof value === 'string') {
        return value
    }
    if (Buffer.isBuffer(value)) {
        return value.toString('utf8')
    }
    return String(value)
}

function findHeader(headers: MessageHeader[] | undefined, name: string): string | null {
    let result: string | null = null
    for (const header of headers ?? []) {
        for (const [key, value] of Object.entries(header)) {
            if (key === name) {
                result = headerValueToString(value)
            }
        }
    }
    return result
}

export function getSourceIdHeader(headers: MessageHeader[] | undefined): string | null {
    const value = findHeader(headers, SOURCE_ID_HEADER)
    if (!value || value.length > MAX_SOURCE_ID_LENGTH) {
        return null
    }
    const match = SOURCE_ID_PATTERN.exec(value)
    if (!match) {
        return null
    }
    const partition = Number(match[3])
    const offset = Number(match[4])
    if (!Number.isSafeInteger(partition) || !Number.isSafeInteger(offset)) {
        return null
    }
    return value
}

function hasRedirectHeader(headers: MessageHeader[] | undefined): boolean {
    return findHeader(headers, REDIRECT_STEP_HEADER) !== null
}

export function resolveSourceIdForMessage(
    message: Pick<Message, 'topic' | 'partition' | 'offset' | 'headers'>,
    generation: string
): string | null {
    const carried = getSourceIdHeader(message.headers)
    if (carried) {
        return carried
    }
    if (hasRedirectHeader(message.headers)) {
        return null
    }
    return deriveSourceId({
        generation,
        topic: message.topic,
        partition: message.partition,
        offset: message.offset,
    })
}
