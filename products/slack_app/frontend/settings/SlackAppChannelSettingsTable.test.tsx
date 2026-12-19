import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { IntegrationType } from '~/types'

import { SlackAppChannelSettingsTable } from './SlackAppChannelSettingsTable'
import { slackAppSettingsLogic } from './slackAppSettingsLogic'

const INTEGRATION: IntegrationType = {
    id: 1,
    kind: 'slack',
    display_name: 'Fake Workspace',
    icon_url: '',
    config: {},
    created_by: null,
    created_at: '2026-01-01T00:00:00Z',
}

const LISTED_CHANNEL = {
    id: 'CLISTED0001',
    name: 'general',
    is_private: false,
    is_member: true,
    is_ext_shared: false,
    is_private_without_access: false,
}

// Past the first page of the list, so only a by-id lookup can name it.
const OFF_PAGE_CHANNEL = { ...LISTED_CHANNEL, id: 'COFFPAGE001', name: 'off-page-channel' }

describe('SlackAppChannelSettingsTable', () => {
    let releaseList: () => void
    let listServed: boolean

    beforeEach(() => {
        listServed = false
        const listHeld = new Promise<void>((resolve) => {
            releaseList = resolve
        })
        useMocks({
            get: {
                '/api/environments/:team_id/integrations/:id/channels': async ({ request }) => {
                    const channelId = new URL(request.url).searchParams.get('channel_id')
                    if (channelId) {
                        // Mirrors the backend: before the list fills the cache, a lookup goes to Slack,
                        // which drops channels the person who connected Slack is not in.
                        return [
                            200,
                            { channels: listServed && channelId === OFF_PAGE_CHANNEL.id ? [OFF_PAGE_CHANNEL] : [] },
                        ]
                    }
                    await listHeld
                    listServed = true
                    return [
                        200,
                        { channels: [LISTED_CHANNEL], lastRefreshedAt: '2026-01-01T00:00:00Z', has_more: true },
                    ]
                },
            },
        })
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it('names a saved channel past the first page when the channel settings load before the channel list', async () => {
        const logic = slackAppSettingsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setChannels([
            {
                slack_channel_id: OFF_PAGE_CHANNEL.id,
                default_integration_id: null,
                default_repository: null,
                untagged_question_mode: null,
                task_instructions: null,
                updated_by_name: null,
                updated_at: null,
                approved_at: null,
                approved_by_name: null,
            },
        ])

        render(
            <Provider>
                <SlackAppChannelSettingsTable integration={INTEGRATION} />
            </Provider>
        )
        releaseList()

        expect(await screen.findByText('#off-page-channel')).toBeInTheDocument()
    })
})
