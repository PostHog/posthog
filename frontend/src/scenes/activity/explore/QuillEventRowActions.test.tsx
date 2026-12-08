import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { initKeaTests } from '~/test/init'
import { EventType } from '~/types'

import { QuillEventRowActions } from './QuillEventRowActions'

const EXCEPTION_EVENT = {
    id: 'event-1',
    uuid: '0190a1b2-0000-0000-0000-000000000001',
    event: '$exception',
    timestamp: '2026-01-01T00:00:00Z',
    distinct_id: 'person-1',
    elements: [],
    properties: { $exception_issue_id: 'issue-1', $exception_fingerprint: 'fingerprint-1' },
} as unknown as EventType

describe('QuillEventRowActions', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it('renders navigation actions as links and the rest as buttons', async () => {
        render(<QuillEventRowActions event={EXCEPTION_EVENT} hideRecordingButton />)

        await userEvent.click(screen.getByLabelText('More actions'))

        const visitIssue = (await screen.findByText('Visit issue')).closest('[role="menuitem"]')
        expect(visitIssue?.tagName).toBe('A')
        expect(visitIssue).toHaveAttribute('href', expect.stringContaining('/error-tracking/issue-1'))
        expect(visitIssue).not.toHaveAttribute('target')

        const copyLink = screen.getByText('Copy link to event').closest('[role="menuitem"]')
        expect(copyLink?.tagName).toBe('BUTTON')
    })
})
