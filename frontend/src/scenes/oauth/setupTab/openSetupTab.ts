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
    const reauthentication = timeSensitiveAuthenticationLogic.findMounted()
    if (
        reauthentication &&
        reauthentication.values.sensitiveSessionExpiresAt.diff(dayjs(), 'seconds') < LOOKAHEAD_EXPIRY_SECONDS
    ) {
        // Authorizing asks for a fresh sign-in on the consent page, and a new tab in front would hide that prompt.
        return 'reauthentication'
    }
    // iPadOS reports a Mac browser, so the server's desktop check lets an iPad through.
    if (/Macintosh/.test(navigator.userAgent) && navigator.maxTouchPoints > 1) {
        return 'touch_device'
    }
    return null
}

// Call this while the Authorize click is being handled, because browsers block a tab opened after a request returns.
export function openSetupTab(eventProperties: OAuthClientEventProperties): Window | null {
    const reason = reasonNotToOpen()
    const tab = reason ? null : window.open('', '_blank')
    if (!tab) {
        posthog.capture(
            'oauth_setup_tab_not_opened',
            { ...eventProperties, reason: reason ?? 'blocked' },
            // The consent page leaves for the application soon after this, which would drop a batched event.
            { transport: 'sendBeacon' }
        )
    }
    return tab
}

export function showSetupTab(tab: Window, clientId: string | null, setupProject: SetupProject | null): void {
    const params = new URLSearchParams()
    if (clientId) {
        params.set('client_id', clientId)
    }
    if (setupProject) {
        params.set('project_id', String(setupProject.id))
    }
    tab.opener = null
    tab.location.href = `${urls.oauthSetupTab()}?${params}`
}
