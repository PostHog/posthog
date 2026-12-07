import { decode } from 'he'
import { useMemo } from 'react'

import { Logo } from 'lib/brand'
import { OAuthConnectionLogos } from 'lib/components/OAuthConnectionLogos/OAuthConnectionLogos'
import { getAppContext } from 'lib/utils/getAppContext'
import { AuthSceneBackdrop } from 'scenes/authentication/shared/authScene/AuthSceneBackdrop'
import { SceneExport } from 'scenes/sceneTypes'

import type { SetupProject } from '../consentSetupProject'
import type { OAuthClientEventProperties } from '../oauthAuthorizeLogic'
import { OAuthSetupTab } from './OAuthSetupTab'

export function OAuthSetupTabScene(): JSX.Element {
    const { application, setupProject, oauthClientEventProperties } = useMemo(() => {
        const appContext = getAppContext()
        const application = appContext?.oauth_setup_tab_application ?? null
        const project = appContext?.oauth_setup_tab_project
        const setupProject: SetupProject | null = project
            ? { id: project.id, name: project.name, organizationName: project.organization_name }
            : null
        const oauthClientEventProperties: OAuthClientEventProperties = {
            oauth_client_name: application?.name ?? null,
            oauth_client_id: application?.client_id ?? null,
        }
        return { application, setupProject, oauthClientEventProperties }
    }, [])
    // The name is HTML-escaped at ingestion, as on the consent page.
    const appName = application ? decode(application.name) : ''

    return (
        <AuthSceneBackdrop className="flex flex-col h-full max-h-full overflow-hidden py-4 px-4 sm:px-6">
            <div className="flex flex-col min-h-0 w-full max-w-2xl mx-auto">
                {application ? (
                    <OAuthConnectionLogos appName={appName} logoUri={application.logo_uri} />
                ) : (
                    <span className="AuthScene__logo shrink-0 block mx-auto mb-4">
                        <Logo size="lg" />
                    </span>
                )}
                <OAuthSetupTab
                    placement="new_tab"
                    appName={appName}
                    setupProject={setupProject}
                    oauthClientEventProperties={oauthClientEventProperties}
                />
            </div>
        </AuthSceneBackdrop>
    )
}

export const scene: SceneExport = {
    component: OAuthSetupTabScene,
}
