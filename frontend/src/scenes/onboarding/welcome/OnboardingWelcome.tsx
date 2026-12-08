import { useValues } from 'kea'

import { SceneExport } from 'scenes/sceneTypes'

import { SceneContent } from '~/layout/scenes/components/SceneContent'

import { ProjectTokenSnippet } from '../flows/control/ProjectTokenSnippet'
import { onboardingWelcomeLogic } from './onboardingWelcomeLogic'
import { WelcomeProductView } from './WelcomeProductView'
import { WelcomeSetupView } from './WelcomeSetupView'

export const scene: SceneExport = {
    component: OnboardingWelcome,
    logic: onboardingWelcomeLogic,
}

export function OnboardingWelcome(): JSX.Element {
    const { selection, connectedApp } = useValues(onboardingWelcomeLogic)

    return (
        <SceneContent>
            <div className="flex flex-wrap items-end justify-between gap-x-4 gap-y-2">
                <div>
                    <h1 className="m-0 text-2xl font-semibold">Welcome to PostHog</h1>
                    {connectedApp ? (
                        <p className="m-0 mt-1 text-secondary">{`You connected PostHog to ${connectedApp.name}.`}</p>
                    ) : null}
                </div>
                <ProjectTokenSnippet />
            </div>
            {selection === 'setup' ? <WelcomeSetupView /> : <WelcomeProductView />}
        </SceneContent>
    )
}
