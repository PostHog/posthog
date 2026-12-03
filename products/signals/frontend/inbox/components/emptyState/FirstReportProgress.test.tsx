import '@testing-library/jest-dom'

import { render } from '@testing-library/react'
import posthog from 'posthog-js'

import { initKeaTests } from '~/test/init'

import { INBOX_EVENTS } from '../../inboxAnalytics'
import { FirstReportProgress } from './FirstReportProgress'

describe('FirstReportProgress', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        jest.restoreAllMocks()
    })

    it('captures Inbox first report card viewed once per mount', () => {
        const capture = jest.spyOn(posthog, 'capture')
        const { rerender } = render(<FirstReportProgress result={{ status: 'pending' }} />)

        expect(capture.mock.calls.filter(([event]) => event === INBOX_EVENTS.FIRST_REPORT_CARD_VIEWED)).toEqual([
            [
                INBOX_EVENTS.FIRST_REPORT_CARD_VIEWED,
                expect.objectContaining({ status: 'pending', inbox_client: 'cloud' }),
                undefined,
            ],
        ])

        rerender(<FirstReportProgress result={{ status: 'running' }} />)
        expect(capture.mock.calls.filter(([event]) => event === INBOX_EVENTS.FIRST_REPORT_CARD_VIEWED)).toHaveLength(1)
    })
})
