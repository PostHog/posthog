import { PluginsServerConfig } from '~/types'

import { EncryptedFields } from '../../utils/encryption-utils'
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
    'WORKFLOWS_TRANSACTIONAL_EMAIL_JWT_SECRET',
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

const POSITIVE_INT_SETTINGS = [
    'CDP_TRANSACTIONAL_CYCLOTRON_MAX_CONNECTIONS',
    'CDP_TRANSACTIONAL_CYCLOTRON_STATEMENT_TIMEOUT_MS',
    'CDP_TRANSACTIONAL_CYCLOTRON_CONNECTION_TIMEOUT_MS',
    'CDP_TRANSACTIONAL_STOP_DRAIN_TIMEOUT_MS',
] as const

const VALID_TEAM_CAP_MODES = new Set(['off', 'shadow', 'enforce'])
const LOOPBACK_HOSTS = new Set(['localhost', '127.0.0.1', '[::1]'])

function hasNonEmptyKeyList(raw: string): boolean {
    return (raw || '')
        .split(',')
        .map((key) => key.trim())
        .some(Boolean)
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
    return raw.split(',').every((part) => /^[1-9]\d*$/.test(part.trim()))
}

export function transactionalApiConfigErrors(config: TransactionalApiParityConfig): string[] {
    const errors: string[] = []

    for (const key of REQUIRED_NON_EMPTY_SETTINGS) {
        if (!config[key]?.trim()) {
            errors.push(`${key} must be set`)
        }
    }

    if (!hasEmailSigningKey(config.ENCRYPTION_SALT_KEYS)) {
        errors.push('ENCRYPTION_SALT_KEYS must contain at least one signing key')
    }

    if (!hasValidSealedStateKeys(config.CDP_SEALED_STATE_KEYS)) {
        errors.push('CDP_SEALED_STATE_KEYS must contain at least one valid 32-byte key')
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

    for (const key of POSITIVE_INT_SETTINGS) {
        const value = config[key]
        if (!Number.isSafeInteger(value) || value <= 0) {
            errors.push(`${key} must be a positive integer`)
        }
    }

    return errors
}

export function assertTransactionalApiConfig(config: TransactionalApiParityConfig): void {
    const errors = transactionalApiConfigErrors(config)
    if (errors.length > 0) {
        throw new Error(`cdp-api-transactional startup config parity check failed: ${errors.join('; ')}`)
    }
}
