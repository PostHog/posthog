import { getCookie } from 'lib/api'
import { uuid } from 'lib/utils/dom'

import { usersRetrieve } from '~/generated/core/api'
import type { UserApi } from '~/generated/core/api.schemas'

import { ImpersonationSessionUncertainError } from './ImpersonationSessionUncertainError'

// The admin OAuth2 success page posts on this channel. Keep the name in sync with posthog/admin/oauth_views.py.
const ADMIN_OAUTH2_CHANNEL = 'posthog_admin_oauth2'
// An abandoned attempt must not fire its login-as when a later sign-in completes.
const ADMIN_OAUTH2_TIMEOUT_MS = 5 * 60 * 1000

async function isAdminOAuth2Verified(): Promise<boolean> {
    const authCheckResponse = await fetch('/admin/auth_check', {
        method: 'GET',
        credentials: 'same-origin',
        redirect: 'manual',
    })
    return authCheckResponse.ok
}

async function ensureAdminOAuth2(): Promise<void> {
    if (await isAdminOAuth2Verified()) {
        return
    }

    const width = 600
    const height = 700
    const left = window.screen.width / 2 - width / 2
    const top = window.screen.height / 2 - height / 2

    const attempt = uuid()
    const authWindow = window.open(
        `/admin/oauth2/success?attempt=${attempt}`,
        'admin_oauth2',
        `width=${width},height=${height},top=${top},left=${left},toolbar=no,location=no,directories=no,status=no,menubar=no,scrollbars=yes,resizable=yes`
    )

    if (!authWindow) {
        throw new Error('Popup blocked. Please allow popups for this site and try again.')
    }

    // Resolve ONLY once the admin session is confirmed. Proceeding without it would fire the
    // impersonation POST against a stale session, which silently fails and forces a retry.
    //
    // The app sends `Cross-Origin-Opener-Policy: same-origin`, so the browser cuts the link to the popup
    // when the popup goes to accounts.google.com. From then on `authWindow.closed` is true although the
    // popup is still open, and the popup cannot reach `window.opener` when it gets back to the success page.
    // So the success page also posts on a BroadcastChannel, which reaches this tab without the opener, and
    // a "closed" popup only means cancelled after this tab gets focus back and /admin/auth_check still fails.
    await new Promise<void>((resolve, reject) => {
        let settled = false
        let checkClosed: ReturnType<typeof setInterval> | null = null
        const channel = typeof BroadcastChannel !== 'undefined' ? new BroadcastChannel(ADMIN_OAUTH2_CHANNEL) : null
        const timeout = setTimeout(() => {
            cleanup()
            reject(new Error('Admin authentication timed out. Please try impersonating again.'))
        }, ADMIN_OAUTH2_TIMEOUT_MS)

        const cleanup = (): void => {
            settled = true
            clearTimeout(timeout)
            if (checkClosed) {
                clearInterval(checkClosed)
            }
            window.removeEventListener('message', handleMessage)
            window.removeEventListener('focus', confirmAfterPopupCloses)
            channel?.close()
        }

        // Anyone can open the success page, and every tab hears the channel. Only the attempt this tab started counts.
        const isThisAttempt = (event: MessageEvent): boolean =>
            event.data?.type === 'oauth2_complete' && event.data.attempt === attempt

        const complete = (): void => {
            if (settled) {
                return
            }
            cleanup()
            resolve()
        }

        const handleMessage = (event: MessageEvent): void => {
            if (event.origin !== window.location.origin) {
                return
            }
            if (isThisAttempt(event)) {
                complete()
            }
        }

        const confirmAfterPopupCloses = async (): Promise<void> => {
            if (settled) {
                return
            }
            const verified = await isAdminOAuth2Verified().catch(() => false)
            if (settled) {
                return
            }
            if (verified) {
                complete()
                return
            }
            cleanup()
            reject(new Error('Admin authentication was cancelled. Please try impersonating again.'))
        }

        window.addEventListener('message', handleMessage)
        if (channel) {
            channel.onmessage = (event: MessageEvent) => {
                if (isThisAttempt(event)) {
                    complete()
                }
            }
        }

        checkClosed = setInterval(() => {
            if (!authWindow.closed) {
                return
            }
            if (checkClosed) {
                clearInterval(checkClosed)
            }
            // While the popup is still signing in, it holds the focus. This tab gets the focus back
            // when the popup really closes, or when the user comes back to this tab.
            if (document.hasFocus()) {
                void confirmAfterPopupCloses()
            } else {
                window.addEventListener('focus', confirmAfterPopupCloses, { once: true })
            }
        }, 500)
    })
}

async function verifyImpersonatedSession(userId: number, readOnly: boolean): Promise<void> {
    let user: UserApi
    try {
        user = await usersRetrieve('@me')
        if (!user || !Number.isSafeInteger(user.id) || user.id <= 0 || typeof user.is_impersonated !== 'boolean') {
            throw new Error('Invalid session identity response')
        }
    } catch (error) {
        throw new ImpersonationSessionUncertainError('Could not verify the session. Reload the page to continue.', {
            cause: error,
        })
    }
    if (user.id !== userId || !user.is_impersonated) {
        const LoginError = user.is_impersonated ? ImpersonationSessionUncertainError : Error
        throw new LoginError('Could not log in as this user. Check that impersonation is allowed and try again.')
    }
    if (user.is_impersonated_read_only !== readOnly) {
        throw new ImpersonationSessionUncertainError('Could not verify the session. Reload the page to continue.')
    }
}

export interface AdminLoginAsParams {
    userId: number
    reason: string
    readOnly: boolean
}

export async function adminLoginAs({ userId, reason, readOnly }: AdminLoginAsParams): Promise<void> {
    await ensureAdminOAuth2()

    let loginResponse: Response
    try {
        loginResponse = await fetch(`/admin/login/user/${userId}/`, {
            method: 'POST',
            credentials: 'same-origin',
            mode: 'cors',
            headers: {
                Accept: 'application/json',
                'X-CSRFToken': getCookie('posthog_csrftoken') as string,
                'Content-Type': 'application/x-www-form-urlencoded',
            },
            body: new URLSearchParams({
                read_only: readOnly ? 'true' : 'false',
                reason,
            }),
        })
        if (loginResponse.ok && (await loginResponse.json())?.success !== true) {
            throw new Error('The login response did not confirm success')
        }
    } catch (error) {
        throw new ImpersonationSessionUncertainError(
            'Could not confirm the login result. Reload the page to continue.',
            {
                cause: error,
            }
        )
    }

    if (!loginResponse.ok) {
        const LoginError =
            loginResponse.status >= 500 || loginResponse.redirected ? ImpersonationSessionUncertainError : Error
        throw new LoginError(`django-loginas request resulted in status ${loginResponse.status}`)
    }

    await verifyImpersonatedSession(userId, readOnly)
}
