import type { Meta, StoryObj } from '@storybook/react'

import type { WarehouseHoglakeBackendStatusApi } from 'products/data_warehouse/frontend/generated/api.schemas'

import { HoglakeBackendDetails } from './HoglakeBackendDetails'

const READY: WarehouseHoglakeBackendStatusApi = {
    enabled: true,
    state: 'ready',
    ready: true,
    write_ready: true,
    status_message: '',
    trino_catalog: 'hoglake',
    deletion_protected: true,
    schema: 'team_123',
}

type Story = StoryObj<typeof HoglakeBackendDetails>
const meta: Meta<typeof HoglakeBackendDetails> = {
    title: 'Scenes-App/Data Warehouse/Settings/Hoglake backend',
    component: HoglakeBackendDetails,
    decorators: [
        (Story) => (
            <div id="target" className="w-160">
                <Story />
            </div>
        ),
    ],
    parameters: {
        viewMode: 'story',
        testOptions: { snapshotBrowsers: ['chromium'], snapshotTargetSelector: '#target' },
    },
    args: { hoglake: READY },
}

export default meta

export const Ready: Story = {}

export const ProvisionedWithMessage: Story = {
    args: {
        hoglake: {
            ...READY,
            state: 'provisioned',
            ready: false,
            status_message: 'Waiting for the catalog to finish setting up the project namespace.',
        },
    },
}

export const Failed: Story = {
    args: {
        hoglake: {
            ...READY,
            state: 'failed',
            ready: false,
            write_ready: false,
            status_message: 'Catalog creation failed: the storage location could not be reached.',
        },
    },
}
