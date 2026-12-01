import { IntegrationType } from '~/cdp/types'
import { IntegrationReference } from '~/cdp/utils/integration-reference'

export type IntegrationDecryptFailureReason = 'undecryptable' | 'nested_ciphertext'

export type IntegrationDecryptFailure = {
    path: string
    reason: IntegrationDecryptFailureReason
}

export type IntegrationSourceRecord = {
    reference: IntegrationReference
    integration: IntegrationType
    expiresAt?: number
    decryptFailures: IntegrationDecryptFailure[]
}

export interface IntegrationSource {
    readonly name: string

    load(references: IntegrationReference[]): Promise<Record<IntegrationReference, IntegrationSourceRecord>>

    loadFromPrimary?(references: IntegrationReference[]): Promise<Record<IntegrationReference, IntegrationSourceRecord>>
}
