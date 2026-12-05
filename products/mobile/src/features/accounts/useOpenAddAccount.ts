import { useRouter } from 'expo-router'
import { useCallback, useRef } from 'react'

import { type StoredAccount, useAuthStore } from '@/auth/authStore'
import { track } from '@/lib/analytics'

/** `feature_reauth`: a feature's Sign in again, for a scope that the active account's grant lacks. */
export type AddAccountSource = 'project_card' | 'settings' | 'feature_reauth'

/**
 * Opens the sign-in screen in add mode. `reauth` is an account to sign in again: the form starts on its host, and a
 * sign-in to the same login replaces its session.
 */
export function useOpenAddAccount(): (from: AddAccountSource, reauth?: StoredAccount) => void {
    const router = useRouter()
    const openedAt = useRef(0)
    return useCallback(
        (from, reauth) => {
            // A card stays touchable while it closes, so a double tap would open the form twice.
            if (Date.now() - openedAt.current < 1000) {
                return
            }
            openedAt.current = Date.now()
            track('mobile_account_add_started', {
                from,
                reauth: reauth !== undefined,
                account_count: useAuthStore.getState().accounts.length,
            })
            router.push({
                pathname: '/sign-in',
                params: reauth ? { mode: 'add', reauth: reauth.key } : { mode: 'add' },
            })
        },
        [router]
    )
}
