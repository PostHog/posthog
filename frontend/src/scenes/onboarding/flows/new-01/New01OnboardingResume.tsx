import { useValues } from 'kea'

import { Button } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { New01OnboardingScope } from 'lib/utils/new01OnboardingProgress'

import { new01OnboardingResumeLogic } from './new01OnboardingResumeLogic'

export function New01OnboardingResume(props: New01OnboardingScope): JSX.Element | null {
    const { resumeUrl } = useValues(new01OnboardingResumeLogic(props))

    if (!resumeUrl) {
        return null
    }

    return (
        <div className="px-4 pt-4">
            <Button variant="link" render={<LinkPrimitive to={resumeUrl} />} data-attr="new-01-onboarding-resume">
                Continue setup
            </Button>
        </div>
    )
}
