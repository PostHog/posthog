import { PluginsServerConfig } from '~/types'

import { EncryptedFields } from '../../utils/encryption-utils'
import { hasJwtKeys } from '../../utils/jwt-utils'
import { hasEmailSigningKey } from '../messaging/helpers/tracking-code'

export type TransactionalApiParityConfig = Pick<
    PluginsServerConfig,
    | 'CLOUD_DEPLOYMENT'
    | 'CYCLOTRON_NODE_DATABASE_URL'
    | 'WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET'
    | 'ENCRYPTION_SALT_KEYS'
    | 'CDP_SEALED_STATE_KEYS'
    | 'SES_REGION'
    | 'SES_ENDPOINT'
    | 'SES_TRACKED_CONFIGURATION_SET'
    | 'SES_UNTRACKED_CONFIGURATION_SET'
    | 'CDP_EMAIL_TRACKING_URL'
    | 'EMAIL_TEAM_SENDING_CAP_MODE'
    | 'CDP_EMAIL_CALLER_FIELDS_TEAMS'
    | 'CDP_EMAIL_UTM_LINK_SCANNER_TEAMS'
    | 'CDP_EMAIL_WORKFLOW_RUN_LINK_TAG_TEAMS'
    | 'CDP_EMAIL_TEMPLATE_TAGS_TEAMS'
    | 'CDP_EMAIL_TEXT_PART_TEAMS'
    | 'CDP_EMAIL_SES_ONE_ATTEMPT_TEAMS'
    | 'CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS'
    | 'CDP_TRANSACTIONAL_CYCLOTRON_STATEMENT_TIMEOUT_MS'
    | 'CDP_TRANSACTIONAL_CYCLOTRON_CONNECTION_TIMEOUT_MS'
    | 'CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS'
>

const REQUIRED_NON_EMPTY_SETTINGS = [
    'CYCLOTRON_NODE_DATABASE_URL',
    'SES_REGION',
    'SES_TRACKED_CONFIGURATION_SET',
    'SES_UNTRACKED_CONFIGURATION_SET',
] as const

const TEAM_LIST_SETTINGS = [
    'CDP_EMAIL_CALLER_FIELDS_TEAMS',
    'CDP_EMAIL_UTM_LINK_SCANNER_TEAMS',
    'CDP_EMAIL_WORKFLOW_RUN_LINK_TAG_TEAMS',
    'CDP_EMAIL_TEMPLATE_TAGS_TEAMS',
    'CDP_EMAIL_TEXT_PART_TEAMS',
    'CDP_EMAIL_SES_ONE_ATTEMPT_TEAMS',
] as const

const MAX_TIMER_MS = 2_147_483_647
const MAX_POOL_CONNECTIONS = 1_000

const BOUNDED_INT_SETTINGS: ReadonlyArray<{
    key:
        | 'CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS'
        | 'CDP_TRANSACTIONAL_CYCLOTRON_STATEMENT_TIMEOUT_MS'
        | 'CDP_TRANSACTIONAL_CYCLOTRON_CONNECTION_TIMEOUT_MS'
        | 'CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS'
    max: number
}> = [
    { key: 'CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS', max: MAX_POOL_CONNECTIONS },
    { key: 'CDP_TRANSACTIONAL_CYCLOTRON_STATEMENT_TIMEOUT_MS', max: MAX_TIMER_MS },
    { key: 'CDP_TRANSACTIONAL_CYCLOTRON_CONNECTION_TIMEOUT_MS', max: MAX_TIMER_MS },
    { key: 'CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS', max: MAX_TIMER_MS },
]

const VALID_TEAM_CAP_MODES = new Set(['off', 'shadow', 'enforce'])
const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]'])
const POSITIVE_INT_PATTERN = /^[1-9]\d*$/
const DEV_DEFAULT_JWT_SECRET = 'local-dev-workflows-transactional-email-jwt'
const DEV_DEFAULT_SEALED_STATE_KEY = '00feed0000feed0000feed0000feed00'
const DEV_DEFAULT_ENCRYPTION_SALT_KEY = '00beef0000beef0000beef0000beef00'

function keyRing(raw: string): string[] {
    return (raw || '')
        .split(',')
        .map((key) => key.trim())
        .filter(Boolean)
}

function hasNonEmptyKeyList(raw: string): boolean {
    return keyRing(raw).length > 0
}

function hasValidSealedStateKeys(raw: string): boolean {
    if (!hasNonEmptyKeyList(raw)) {
        return false
    }
    try {
        new EncryptedFields(raw)
        return true
    } catch {
        return false
    }
}

function parseHttpUrl(raw: string): URL | null {
    try {
        const parsed = new URL(raw)
        if ((parsed.protocol === 'http:' || parsed.protocol === 'https:') && parsed.hostname.length > 0) {
            return parsed
        }
        return null
    } catch {
        return null
    }
}

function isValidTeamList(raw: string): boolean {
    if (raw.trim() === '' || raw === '*') {
        return true
    }
    return raw.split(',').every((part) => POSITIVE_INT_PATTERN.test(part.trim()))
}

function isWithinBounds(value: number, max: number): boolean {
    return Number.isSafeInteger(value) && value >= 1 && value <= max
}

export function transactionalApiConfigErrors(
    config: TransactionalApiParityConfig,
    env: NodeJS.ProcessEnv = process.env
): string[] {
    const errors: string[] = []

    for (const key of REQUIRED_NON_EMPTY_SETTINGS) {
        if (!config[key]?.trim()) {
            errors.push(`${key} must be set`)
        }
    }

    if (!hasJwtKeys(config.WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET)) {
        errors.push('WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET must contain at least one key')
    } else if (
        config.CLOUD_DEPLOYMENT &&
        keyRing(config.WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET).includes(DEV_DEFAULT_JWT_SECRET)
    ) {
        errors.push('WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET must not contain the dev default key in hosted cloud')
    }

    if (!hasEmailSigningKey(config.ENCRYPTION_SALT_KEYS)) {
        errors.push('ENCRYPTION_SALT_KEYS must contain at least one signing key')
    } else if (
        config.CLOUD_DEPLOYMENT &&
        keyRing(config.ENCRYPTION_SALT_KEYS).includes(DEV_DEFAULT_ENCRYPTION_SALT_KEY)
    ) {
        errors.push('ENCRYPTION_SALT_KEYS must not contain the dev default key in hosted cloud')
    }

    if (!hasValidSealedStateKeys(config.CDP_SEALED_STATE_KEYS)) {
        errors.push('CDP_SEALED_STATE_KEYS must contain at least one valid 32-byte key')
    } else if (
        config.CLOUD_DEPLOYMENT &&
        keyRing(config.CDP_SEALED_STATE_KEYS).includes(DEV_DEFAULT_SEALED_STATE_KEY)
    ) {
        errors.push('CDP_SEALED_STATE_KEYS must not contain the dev default key in hosted cloud')
    }

    if (config.SES_ENDPOINT.trim() && !parseHttpUrl(config.SES_ENDPOINT.trim())) {
        errors.push('SES_ENDPOINT must be empty or a valid http(s) URL')
    }

    const trackingUrl = parseHttpUrl(config.CDP_EMAIL_TRACKING_URL.trim())
    if (!trackingUrl) {
        errors.push('CDP_EMAIL_TRACKING_URL must be a valid http(s) URL')
    } else if (config.CLOUD_DEPLOYMENT && LOOPBACK_HOSTS.has(trackingUrl.hostname.toLowerCase())) {
        errors.push('CDP_EMAIL_TRACKING_URL must not point to localhost in hosted cloud')
    }

    const capMode = config.EMAIL_TEAM_SENDING_CAP_MODE.trim().toLowerCase()
    if (!VALID_TEAM_CAP_MODES.has(capMode)) {
        errors.push('EMAIL_TEAM_SENDING_CAP_MODE must be off, shadow, or enforce')
    }

    for (const key of TEAM_LIST_SETTINGS) {
        if (!isValidTeamList(config[key])) {
            errors.push(`${key} must be empty, "*", or comma-separated positive team IDs`)
        }
    }

    for (const { key, max } of BOUNDED_INT_SETTINGS) {
        const raw = Object.prototype.hasOwnProperty.call(env, key) ? env[key] : undefined
        if (raw !== undefined) {
            const trimmed = raw.trim()
            if (!POSITIVE_INT_PATTERN.test(trimmed) || !isWithinBounds(Number(trimmed), max)) {
                errors.push(`${key} must be a positive integer between 1 and ${max}`)
                continue
            }
        }
        if (!isWithinBounds(config[key], max)) {
            errors.push(`${key} must be a positive integer between 1 and ${max}`)
        }
    }

    return errors
}

export function assertTransactionalApiConfig(
    config: TransactionalApiParityConfig,
    env: NodeJS.ProcessEnv = process.env
): void {
    const errors = transactionalApiConfigErrors(config, env)
    if (errors.length > 0) {
        throw new Error(`cdp-api-transactional startup config parity check failed: ${errors.join('; ')}`)
    }
}
