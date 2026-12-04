import type { Meta, StoryObj } from '@storybook/react'

import { SignalSourceConfig, SignalSourceProduct, SignalSourceType } from '../../types'
import { SourceMinOccurrencesModal } from './SourceMinOccurrencesModal'

function sourceConfig(config: Record<string, any>): SignalSourceConfig {
    return {
        id: 'config-sentry-issue',
        source_product: SignalSourceProduct.Sentry,
        source_type: SignalSourceType.Issue,
        enabled: true,
        config,
        created_at: '2024-03-20T00:00:00Z',
        updated_at: '2024-03-20T00:00:00Z',
        status: null,
    }
}

function ModalHarness({ config }: { config: Record<string, any> }): JSX.Element {
    return <SourceMinOccurrencesModal sourceConfig={sourceConfig(config)} sourceLabel="Sentry" onClose={() => {}} />
}

const meta: Meta<typeof ModalHarness> = {
    title: 'Scenes-App/Inbox/SourceMinOccurrencesModal',
    component: ModalHarness,
    parameters: {
        layout: 'fullscreen',
        viewMode: 'story',
        mockDate: '2024-03-20',
        testOptions: { waitForSelector: '[data-attr="signal-source-min-event-count"]' },
    },
}
export default meta

type Story = StoryObj<typeof ModalHarness>

export const NoMinimums: Story = {
    args: { config: {} },
}

export const EventMinimumSet: Story = {
    args: { config: { min_event_count: 25 } },
}
