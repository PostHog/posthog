import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { MessagingMessageApi } from 'products/workflows/frontend/generated/api.schemas'

import { MessagingPeekCode } from './MessagingPeekCode'
import { messagingPeekLogic } from './messagingPeekLogic'

const FLOW = '01a24731-0000-4000-8000-000000000001'
const TEMPLATE = '01a24731-0000-4000-8000-0000000000aa'

const RECEIPT: MessagingMessageApi = {
    workflow_id: FLOW,
    name: 'Receipt',
    kind: 'transactional',
    channels: ['email'],
    status: 'active',
    broadcast_state: null,
    is_code_send: false,
    code_email_id: null,
    template_id: TEMPLATE,
    email_sending_paused: false,
    paused: false,
    updated_at: '2026-12-01T00:00:00Z',
    needs_attention: false,
    attention_reasons: [],
    counts: {
        email_sent: 10,
        email_delivered: 10,
        email_opened: 0,
        email_clicked: 0,
        email_bounced: 0,
        email_bounced_hard: 0,
        email_complained: 0,
        email_failed: 0,
        push_sent: 0,
        push_skipped: 0,
        push_failed: 0,
        push_opened: 0,
        workflow_conversions: 0,
    },
    sent_delta_pct: null,
    sent_series: null,
    bounce_series: null,
    open_series: null,
    click_series: null,
}

describe('MessagingPeekCode', () => {
    let release: () => void

    beforeEach(() => {
        const held = new Promise<void>((resolve) => {
            release = resolve
        })
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/:id/': async () => {
                    await held
                    return [200, { id: FLOW, name: 'Receipt', trigger: { type: 'api' } }]
                },
            },
        })
        initKeaTests()
        messagingPeekLogic.mount()
    })

    afterEach(() => {
        cleanup()
        messagingPeekLogic.unmount()
    })

    function renderTab(message: MessagingMessageApi): void {
        messagingPeekLogic.actions.openPeek(message)
        render(
            <Provider>
                <MessagingPeekCode message={message} />
            </Provider>
        )
    }

    it.each<[string, string, boolean]>([
        ['a UUID template id', TEMPLATE, true],
        ['a saved template id that is not a UUID', '../../settings', false],
    ])('offers the template link only for %s', (_, templateId, offered) => {
        renderTab({ ...RECEIPT, template_id: templateId })

        expect(screen.queryByText('Open the template') !== null).toBe(offered)
    })

    it('waits for the workflow before it names the trigger, and calls an API trigger a send from code', async () => {
        renderTab({ ...RECEIPT, template_id: null })
        const whileLoading = screen.queryByText(/No trigger set up yet|Couldn't load the trigger/)
        release()
        await screen.findByText('When your code calls the API')

        expect([whileLoading, screen.queryByText(/This message is not sent from code/)]).toEqual([null, null])
    })

    it('says the trigger could not load when the workflow request fails', async () => {
        useMocks({ get: { '/api/projects/:team_id/hog_flows/:id/': () => [500, { detail: 'Server error' }] } })
        renderTab({ ...RECEIPT, template_id: null })

        expect(
            await screen.findByText("Couldn't load the trigger. Open the message in the editor to see it.")
        ).toBeInTheDocument()
    })
})
