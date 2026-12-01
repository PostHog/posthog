import { timingSafeEqual } from 'node:crypto'

import { isFeatureFlagEnabled } from '~/common/utils/posthog'

import { IntegrationType } from '../types'
import type { EncryptedFields } from './encryption-utils'

export const INTEGRATION_REF_KEY = '$integration_ref'
export const INTEGRATION_REF_SIG_KEY = '$integration_ref_sig'

const INTEGRATION_REF_PURPOSE = 'integration-input-ref'

export type IntegrationInputRef = { [INTEGRATION_REF_KEY]: IntegrationType['id']; [INTEGRATION_REF_SIG_KEY]?: unknown }

export type IntegrationRefSigner = Pick<EncryptedFields, 'sign' | 'signatures'>

const integrationRefSigningBase = (teamId: number, inputKey: string, id: IntegrationType['id']): string =>
    JSON.stringify([teamId, inputKey, String(id)])

export const signIntegrationRef = (
    signer: IntegrationRefSigner,
    teamId: number,
    inputKey: string,
    id: IntegrationType['id']
): string => signer.sign(INTEGRATION_REF_PURPOSE, integrationRefSigningBase(teamId, inputKey, id))

export const isSignedIntegrationRef = (
    signer: IntegrationRefSigner,
    teamId: number,
    inputKey: string,
    ref: IntegrationInputRef
): boolean => {
    const signature = ref[INTEGRATION_REF_SIG_KEY]
    if (typeof signature !== 'string') {
        return false
    }
    const given = Buffer.from(signature)
    return signer
        .signatures(INTEGRATION_REF_PURPOSE, integrationRefSigningBase(teamId, inputKey, ref[INTEGRATION_REF_KEY]))
        .some((accepted) => {
            const expected = Buffer.from(accepted)
            return expected.length === given.length && timingSafeEqual(expected, given)
        })
}

const isPlainObject = (value: unknown): value is Record<string, unknown> =>
    typeof value === 'object' && value !== null && !Array.isArray(value)

const isIntegrationId = (value: unknown): value is IntegrationType['id'] =>
    typeof value === 'number' || (typeof value === 'string' && value.length > 0)

export const isIntegrationRef = (value: unknown): value is IntegrationInputRef =>
    isPlainObject(value) && isIntegrationId(value[INTEGRATION_REF_KEY])

const serverResolvedIntegrations = new WeakSet<object>()

export const markServerResolvedIntegration = <T extends object>(value: T): T => {
    serverResolvedIntegrations.add(value)
    return value
}

export const hasIntegrationRef = (inputs: Record<string, unknown>): boolean =>
    Object.values(inputs).some(
        (value) => isIntegrationRef(value) || (Array.isArray(value) && value.some(isIntegrationRef))
    )

export function replaceIntegrationInputsWithRefs(
    inputs: Record<string, any>,
    signRef: (inputKey: string, id: IntegrationType['id']) => string
): Record<string, any> {
    let changed = false
    const result: Record<string, any> = {}
    for (const [key, value] of Object.entries(inputs)) {
        const toRef = (item: unknown): unknown =>
            isPlainObject(item) && serverResolvedIntegrations.has(item) && isIntegrationId(item.$integration_id)
                ? {
                      [INTEGRATION_REF_KEY]: item.$integration_id,
                      [INTEGRATION_REF_SIG_KEY]: signRef(key, item.$integration_id),
                  }
                : item
        const next = Array.isArray(value) ? value.map(toRef) : toRef(value)
        if (Array.isArray(value) ? (next as unknown[]).some((item, i) => item !== value[i]) : next !== value) {
            changed = true
            result[key] = next
        } else {
            result[key] = value
        }
    }
    return changed ? result : inputs
}

const FLAG_KEY = 'cdp-integration-input-refs'
const FLAG_DISTINCT_ID = 'cdp-cyclotron-job-queue'
const FLAG_TTL_MS = 60_000

export class IntegrationInputRefsRollout {
    private enabled = false
    private expiresAt = 0
    private refreshing = false

    constructor(private evaluate: () => Promise<boolean> = () => isFeatureFlagEnabled(FLAG_KEY, FLAG_DISTINCT_ID)) {}

    public isEnabled(): boolean {
        if (!this.refreshing && Date.now() >= this.expiresAt) {
            this.refreshing = true
            void this.evaluate()
                .then((enabled) => {
                    this.enabled = enabled
                })
                .catch(() => {
                    this.enabled = false
                })
                .finally(() => {
                    this.expiresAt = Date.now() + FLAG_TTL_MS
                    this.refreshing = false
                })
        }
        return this.enabled
    }
}
