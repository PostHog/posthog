import '@testing-library/jest-dom'

import { cleanup, render } from '@testing-library/react'
import { Provider } from 'kea'
import { router } from 'kea-router'

import { initKeaTests } from '~/test/init'

import type { MessagingFilterOptionApi } from 'products/workflows/frontend/generated/api.schemas'

import { MessagingMessageFilter } from './MessagingMessageFilter'
import { messagingOverviewLogic } from './messagingOverviewLogic'

const OPTIONS: MessagingFilterOptionApi[] = ['Welcome', 'Renewal'].map((name, i) => ({
    workflow_id: `0193a1b2-0000-7000-8000-00000000000${i + 1}`,
    name,
    kind: 'workflow',
    channels: ['email'],
}))
const REMOVED = '0193a1b2-0000-7000-8000-000000000009'

describe('MessagingMessageFilter', () => {
    afterEach(cleanup)

    it.each([
        ['every message when the URL names none', '/messaging', 'Messages: All (2)'],
        ['the listed messages a saved link names', `/messaging?messages=${OPTIONS[0].workflow_id}`, 'Messages: 1 of 2'],
        [
            'a saved link that names every message, which leaves out messages added later',
            `/messaging?messages=${OPTIONS.map((option) => option.workflow_id).join(',')}`,
            'Messages: 2 of 2',
        ],
        ['no messages when a saved link names only removed ones', `/messaging?messages=${REMOVED}`, 'Messages: 0 of 2'],
    ])('counts %s', (_, url, label) => {
        initKeaTests()
        router.actions.push(url)
        const logic = messagingOverviewLogic()
        logic.mount()

        const { container } = render(
            <Provider>
                <MessagingMessageFilter options={OPTIONS} />
            </Provider>
        )

        expect(container.querySelector('[data-attr="messaging-overview-message-filter"]')).toHaveTextContent(label)
        logic.unmount()
    })
})
