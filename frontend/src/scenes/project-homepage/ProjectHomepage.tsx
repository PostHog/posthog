import './ProjectHomepage.scss'

import { useValues } from 'kea'
import { Suspense } from 'react'

import { SpinnerOverlay } from 'lib/lemon-ui/Spinner'
import { lazyWithRetry } from 'lib/utils/retryImport'
import { New01OnboardingResume } from 'scenes/onboarding/flows/new-01/New01OnboardingResume'
import { projectHomepageLogic } from 'scenes/project-homepage/projectHomepageLogic'
import { SceneContentFallback } from 'scenes/SceneContentFallback'
import { SceneExport } from 'scenes/sceneTypes'
import { teamLogic } from 'scenes/teamLogic'
import { userLogic } from 'scenes/userLogic'

import { importAiFirstHomepage, importTodayHome } from './importProjectHomepage'

const AiFirstHomepage = lazyWithRetry(() => importAiFirstHomepage().then((m) => ({ default: m.AiFirstHomepage })))
const TodayHome = lazyWithRetry(() => importTodayHome().then((m) => ({ default: m.TodayHome })))

export const scene: SceneExport = {
    component: ProjectHomepage,
    logic: projectHomepageLogic,
}

export function ProjectHomepage(): JSX.Element {
    const { todayHomeEnabled } = useValues(projectHomepageLogic)
    const { currentTeam } = useValues(teamLogic)
    const { user } = useValues(userLogic)
    return (
        <div className="flex-1 min-h-0">
            {user?.organization && currentTeam && (
                <New01OnboardingResume userId={user.id} organizationId={user.organization.id} teamId={currentTeam.id} />
            )}
            <Suspense
                fallback={
                    <SceneContentFallback>
                        <SpinnerOverlay sceneLevel />
                    </SceneContentFallback>
                }
            >
                {todayHomeEnabled ? <TodayHome /> : <AiFirstHomepage />}
            </Suspense>
        </div>
    )
}
