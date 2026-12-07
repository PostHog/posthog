import posthog from 'posthog-js'

import {
    LOOKAHEAD_EXPIRY_SECONDS,
    timeSensitiveAuthenticationLogic,
} from 'lib/components/TimeSensitiveAuthentication/timeSensitiveAuthenticationLogic'
import { dayjs } from 'lib/dayjs'
import { urls } from 'scenes/urls'

import type { SetupProject } from '../consentSetupProject'
import type { OAuthClientEventProperties } from '../oauthAuthorizeLogic'

// pinned: values of the `reason` property on `oauth_setup_tab_not_opened`
type SetupTabNotOpenedReason = 'reauthentication' | 'touch_device' | 'blocked'

function reasonNotToOpen(): SetupTabNotOpenedReason | null {
    const sessionExpiresAt = timeSensitiveAuthenticationLogic.findMounted()?.values.sensitiveSessionExpiresAt
    // Authorizing asks for a fresh sign-in on the consent page, and a new tab in front would hide that prompt.
    // The server sends no expiry while a step-up sign-in is pending, which leaves the date invalid.
    if (
        sessionExpiresAt &&
        (!sessionExpiresAt.isValid() || sessionExpiresAt.diff(dayjs(), 'seconds') < LOOKAHEAD_EXPIRY_SECONDS)
    ) {
        return 'reauthentication'
    }
    // iPads and large Android tablets ask for desktop sites, so the server's desktop check lets them through.
    if (/Macintosh|X11; Linux/.test(navigator.userAgent) && navigator.maxTouchPoints > 1) {
        return 'touch_device'
    }
    return null
}

// Call this while the Authorize click is being handled, because browsers block a tab opened after a request returns.
export function openSetupTab(eventProperties: OAuthClientEventProperties): Window | null {
    const reason = reasonNotToOpen()
    const tab = reason ? null : window.open('', '_blank')
    if (tab) {
        // The opener is cleared before the grant, because setting it throws once the person takes the tab to another site.
        tab.opener = null
    } else {
        posthog.capture(
            'oauth_setup_tab_not_opened',
            { ...eventProperties, reason: reason ?? 'blocked' },
            // The consent page leaves for the application soon after this, which would drop a batched event.
            { transport: 'sendBeacon' }
        )
    }
    return tab
}

export function showSetupTab(
    tab: Window | null,
    clientId: string | undefined,
    setupProject: SetupProject | null
): void {
    if (!tab || tab.closed) {
        return
    }
    const params = new URLSearchParams()
    if (clientId) {
        params.set('client_id', clientId)
    }
    if (setupProject) {
        params.set('project_id', String(setupProject.id))
    }
    try {
        tab.location.href = `${urls.oauthSetupTab()}?${params}`
    } catch (error) {
        // The authorization code is already issued, so an error here must not stop the redirect to the application.
        posthog.captureException(error)
        tab.close()
    }
}
