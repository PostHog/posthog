import { IntegrationType } from '~/types'

export type PushIdentityVerificationMode = 'disabled' | 'optional' | 'required'

export const PUSH_IDENTITY_VERIFICATION_MODES: PushIdentityVerificationMode[] = ['disabled', 'optional', 'required']

export const PUSH_IDENTITY_VERIFICATION_DEFAULT: PushIdentityVerificationMode = 'disabled'

export function resolvePushIdentityVerification(integration?: IntegrationType | null): PushIdentityVerificationMode {
    const stored = integration?.config?.push_identity_verification
    return PUSH_IDENTITY_VERIFICATION_MODES.includes(stored) ? stored : PUSH_IDENTITY_VERIFICATION_DEFAULT
}

export function pushIdentityVerificationPayload(
    mode: PushIdentityVerificationMode,
    integration?: IntegrationType | null
): { push_identity_verification?: PushIdentityVerificationMode } {
    return mode === resolvePushIdentityVerification(integration) ? {} : { push_identity_verification: mode }
}

export function resolvePushIdentityPublicKey(integration?: IntegrationType | null): string {
    const stored = integration?.config?.push_identity_public_keys
    return Array.isArray(stored) && typeof stored[0] === 'string' ? stored[0] : ''
}

export function pushIdentityPublicKeysPayload(
    publicKey: string,
    integration?: IntegrationType | null
): { push_identity_public_keys?: string[] } {
    const trimmed = publicKey.trim()
    if (trimmed === resolvePushIdentityPublicKey(integration)) {
        return {}
    }
    return { push_identity_public_keys: trimmed ? [trimmed] : [] }
}

export function pushIdentityPublicKeyError(mode: PushIdentityVerificationMode, publicKey: string): string | undefined {
    return mode === 'required' && !publicKey.trim() ? 'Public key is required to verify identity tokens' : undefined
}
