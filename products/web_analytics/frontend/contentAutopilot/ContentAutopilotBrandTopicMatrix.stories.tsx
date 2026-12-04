import type { Meta, StoryFn } from '@storybook/react'
import { useState } from 'react'

import { type BrandTopicMetric, brandTopicMatrix } from './brandTopicMatrix'
import { ContentAutopilotBrandTopicMatrix } from './ContentAutopilotBrandTopicMatrix'
import { EXAMPLE_PROMPT_SET_RANKINGS } from './contentAutopilotStoryFixtures'

const meta: Meta<typeof ContentAutopilotBrandTopicMatrix> = {
    title: 'Products/Web Analytics/Content autopilot/Brands by topic',
    component: ContentAutopilotBrandTopicMatrix,
    parameters: {
        // A single-scene card: the stories render in CI so an error fails it, without baselines to approve.
        testOptions: { snapshotBrowsers: [] },
    },
}

export default meta

const MATRIX = brandTopicMatrix(EXAMPLE_PROMPT_SET_RANKINGS)

const Matrix = ({ initialMetric }: { initialMetric: BrandTopicMetric }): JSX.Element => {
    const [metric, setMetric] = useState(initialMetric)
    return (
        <div className="p-6" data-quill>
            <ContentAutopilotBrandTopicMatrix
                matrix={MATRIX}
                metric={metric}
                onMetricChange={setMetric}
                onOpenCell={() => {}}
            />
        </div>
    )
}

export const Visibility: StoryFn<typeof ContentAutopilotBrandTopicMatrix> = () => <Matrix initialMetric="visibility" />

export const FirstMention: StoryFn<typeof ContentAutopilotBrandTopicMatrix> = () => <Matrix initialMetric="position" />

export const Dark: StoryFn<typeof ContentAutopilotBrandTopicMatrix> = () => <Matrix initialMetric="visibility" />
Dark.globals = { theme: 'dark' }
Dark.parameters = { testOptions: { snapshotBrowsers: [], skipLightMode: true } }

export const Narrow: StoryFn<typeof ContentAutopilotBrandTopicMatrix> = () => <Matrix initialMetric="visibility" />
Narrow.parameters = { testOptions: { snapshotBrowsers: [], viewport: { width: 390, height: 640 } } }
