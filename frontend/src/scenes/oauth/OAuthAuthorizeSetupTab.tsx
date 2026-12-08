import { useValues } from 'kea'
import { Suspense } from 'react'

import { PostHogErrorBoundary } from '@posthog/react'

import { OAuthAuthorizeLayout } from './OAuthAuthorizeLayout'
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

    const fallbackPage = <OAuthAuthorizeLayout>{fallback}</OAuthAuthorizeLayout>
    if (connectSetupTabPlacement !== 'same_tab' || !authorizationGranted) {
        return fallbackPage
    }
    return (
        <PostHogErrorBoundary fallback={fallbackPage}>
            <Suspense fallback={fallbackPage}>
                <OAuthAuthorizeLayout showLogos={false}>
                    <LazyOAuthSetupTab.Component
                        placement="same_tab"
                        appName={appName}
                        setupProject={setupProject}
                        oauthClientEventProperties={oauthClientEventProperties}
                        redirectUrl={redirectUrl}
                    />
                </OAuthAuthorizeLayout>
            </Suspense>
        </PostHogErrorBoundary>
    )
}
