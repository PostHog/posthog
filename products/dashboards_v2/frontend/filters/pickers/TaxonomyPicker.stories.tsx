import type { Meta, StoryObj } from '@storybook/react'

import { TaxonomyPicker } from './TaxonomyPicker'
import { storyKinds, storyValues } from './taxonomyStoryData'

const meta: Meta<typeof TaxonomyPicker> = {
    title: 'Products/Dashboards v2/TaxonomyPicker',
    component: TaxonomyPicker,
    args: { onPick: () => {} },
    render: (args) => (
        <div className="inline-block rounded border bg-surface-primary">
            <TaxonomyPicker {...args} />
        </div>
    ),
}
export default meta

type Story = StoryObj<typeof TaxonomyPicker>

export const Sections: Story = { args: { kinds: storyKinds(), namespace: 'sections' } }

export const Compact: Story = { args: { kinds: storyKinds(), variant: 'compact', namespace: 'compact' } }

export const Split: Story = {
    args: { kinds: storyKinds(), variant: 'split', loadValues: storyValues, namespace: 'split' },
}

export const OneKind: Story = { args: { kinds: storyKinds(), startKind: 'event', namespace: 'one-kind' } }

export const Loading: Story = {
    args: { kinds: storyKinds({ delayMs: 1e9 }), namespace: 'loading' },
    parameters: { testOptions: { snapshotBrowsers: [] } },
}

export const Sampling: Story = {
    args: { kinds: storyKinds({ seenDelayMs: 1e9 }), startKind: 'event', namespace: 'sampling' },
    parameters: { testOptions: { snapshotBrowsers: [] } },
}
