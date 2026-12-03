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

/** The default: tabs per kind, the top six of each kind on All, with how often each property is set. */
export const Sections: Story = { args: { kinds: storyKinds(), namespace: 'sections' } }

/** One line a row and no bars, for a narrow popover. */
export const Compact: Story = { args: { kinds: storyKinds(), variant: 'compact', namespace: 'compact' } }

/** A pane beside the list shows the row under the pointer and its commonest values. */
export const Split: Story = {
    args: { kinds: storyKinds(), variant: 'split', loadValues: storyValues, namespace: 'split' },
}

/** One kind's tab: the properties in use, then the rest, with feature flag properties folded away. */
export const OneKind: Story = { args: { kinds: storyKinds(), startKind: 'event', namespace: 'one-kind' } }

/** Before the lists arrive. */
export const Loading: Story = {
    args: { kinds: storyKinds({ delayMs: 1e9 }), namespace: 'loading' },
    parameters: { testOptions: { snapshotBrowsers: [] } },
}
