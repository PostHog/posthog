import { useValues } from 'kea'

import { Spinner, TooltipProvider } from '@posthog/quill'

import { teamLogic } from 'scenes/teamLogic'
import { userLogic } from 'scenes/userLogic'

import { New01OnboardingFlow } from './New01OnboardingFlow'

export function New01Onboarding(): JSX.Element {
    const { currentTeam } = useValues(teamLogic)
    const { user } = useValues(userLogic)
    return (
        <div data-quill className="@container min-h-screen bg-background text-foreground px-5 py-6 sm:px-8 sm:py-10">
            <div className="max-w-3xl mx-auto">
                <TooltipProvider>
                    {currentTeam?.organization && user ? (
                        <New01OnboardingFlow
                            key={`${user.id}.${currentTeam.id}`}
                            userId={user.id}
                            organizationId={currentTeam.organization}
                            teamId={currentTeam.id}
                        />
                    ) : (
                        <Spinner />
                    )}
                </TooltipProvider>
            </div>
        </div>
    )
}
