import posthog from 'posthog-js'

import { LemonDialog, lemonToast } from '@posthog/lemon-ui'

import { ApiError } from 'lib/api-error'

import { serviceAccountsDisableCreate, serviceAccountsEnableCreate } from '~/generated/core/api'
import type { ServiceAccountApi } from '~/generated/core/api.schemas'

export function accountStatusAction(account: ServiceAccountApi): string {
    return account.is_active ? 'Disable' : 'Enable'
}

export function confirmAccountStatusChange(
    organizationId: string,
    account: ServiceAccountApi,
    onSuccess: (updated: ServiceAccountApi) => void
): void {
    const disabling = account.is_active
    const action = accountStatusAction(account)
    LemonDialog.open({
        title: `${action} service account "${account.name}"?`,
        description: disabling
            ? 'Its API keys will stop working. You can enable the account again to restore access.'
            : 'Any API keys that are still valid will work again.',
        shouldAwaitSubmit: true,
        secondaryButton: { children: 'Cancel' },
        primaryButton: {
            children: action,
            status: disabling ? 'danger' : undefined,
            onClick: async () => {
                const update = disabling ? serviceAccountsDisableCreate : serviceAccountsEnableCreate
                let updated: ServiceAccountApi
                try {
                    updated = await update(organizationId, account.id)
                } catch (error) {
                    lemonToast.error(
                        error instanceof ApiError && error.detail
                            ? error.detail
                            : `Couldn't ${action.toLowerCase()} the service account. Try again.`,
                        { capturedMessage: 'Service account status change failed' }
                    )
                    throw error
                }
                onSuccess(updated)
                posthog.capture(disabling ? 'service account disabled' : 'service account enabled')
            },
        },
    })
}
