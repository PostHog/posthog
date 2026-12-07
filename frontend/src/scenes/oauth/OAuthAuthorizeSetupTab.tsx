import { useValues } from 'kea'
import { Suspense } from 'react'

import { PostHogErrorBoundary } from '@posthog/react'

import { oauthAuthorizeLogic } from './oauthAuthorizeLogic'
import { LazyOAuthSetupTab } from './setupTab/LazyOAuthSetupTab'

export function OAuthAuthorizeSetupTab({ fallback }: { fallback: JSX.Element }): JSX.Element {
    const {
        connectSetupTabPlacement,
        authorizationGranted,
        appName,
        setupProject,
        oauthClientEventProperties,
        redirectUrl,
    } = useValues(oauthAuthorizeLogic)

    if (connectSetupTabPlacement !== 'same_tab' || !authorizationGranted) {
        return fallback
    }
    return (
        <PostHogErrorBoundary fallback={fallback}>
            <Suspense fallback={fallback}>
                <LazyOAuthSetupTab.Component
                    placement="same_tab"
                    appName={appName}
                    setupProject={setupProject}
                    oauthClientEventProperties={oauthClientEventProperties}
                    redirectUrl={redirectUrl}
                />
            </Suspense>
        </PostHogErrorBoundary>
    )
}
