import type { Meta, StoryObj } from '@storybook/react'
import { useMountedLogic } from 'kea'

import { FEATURE_FLAGS } from 'lib/constants'
import { urls } from 'scenes/urls'

import { ExploreOnboarding } from './ExploreOnboarding'
import { exploreOnboardingLogic } from './exploreOnboardingLogic'

const meta: Meta = {
    title: 'Scenes-Other/Onboarding/ExploreOnboarding',
    parameters: {
        layout: 'fullscreen',
        pageUrl: urls.onboarding(),
        featureFlags: {
            [FEATURE_FLAGS.ONBOARDING_FLOW_SELECTOR]: 'explore',
        },
        testOptions: {
            snapshotBrowsers: [],
        },
    },
}

export default meta

type Story = StoryObj<typeof meta>

export const StepOneIngest: Story = {
    render: () => <ExploreOnboarding />,
}

export const StepThreeMonitor: Story = {
    render: () => {
        const logic = useMountedLogic(exploreOnboardingLogic)
        logic.actions.setStepIndex(2)
        return <ExploreOnboarding />
    },
}

export const StepFivePickArea: Story = {
    render: () => {
        const logic = useMountedLogic(exploreOnboardingLogic)
        logic.actions.setStepIndex(4)
        return <ExploreOnboarding />
    },
}
