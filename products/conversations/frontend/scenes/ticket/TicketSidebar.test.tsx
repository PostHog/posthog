import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { initKeaTests } from '~/test/init'

import type { Ticket } from '../../types'
import { TicketSidebar } from './TicketSidebar'
import { type TicketSidebarState, useTicketSidebar } from './useTicketSidebar'

jest.mock('lib/hooks/useFeatureFlag', () => ({ useFeatureFlag: jest.fn() }))
jest.mock('./useTicketSidebar', () => ({ useTicketSidebar: jest.fn() }))
jest.mock('../../components/SupportTicketSidebarWidgets/SupportTicketSidebarWidgets', () => ({
    SupportTicketSidebarWidgets: () => null,
}))

function sidebarState(): TicketSidebarState {
    return {
        ticket: null,
        status: 'new',
        priority: null,
        assignee: null,
        tags: [],
        snoozedUntil: null,
        ticketUpdating: false,
        ticketDeleting: false,
        deleteDisabledReason: undefined,
        setStatus: jest.fn(),
        setPriority: jest.fn(),
        setAssignee: jest.fn(),
        setTags: jest.fn(),
        setSnoozedUntil: jest.fn(),
        deleteTicket: jest.fn(),
        confirmDeleteTicket: jest.fn(),
        user: null,
    }
}

describe('TicketSidebar', () => {
    beforeEach(() => {
        initKeaTests()
        jest.mocked(useTicketSidebar).mockReturnValue(sidebarState())
    })

    afterEach(cleanup)

    // Delete sat alone behind an icon-only "…" menu and agents stopped finding it.
    // It must stay one click away in both sidebars.
    test.each([
        ['LemonUI', false],
        ['quill', true],
    ])('the %s sidebar shows delete ticket without opening a menu', (_, todayRailNav) => {
        jest.mocked(useFeatureFlag).mockReturnValue(todayRailNav)

        const { container } = render(<TicketSidebar ticketId="ticket-1" />)

        const deleteButton = container.querySelector('[data-attr="ticket-delete"]')
        expect(deleteButton).toHaveAccessibleName('Delete ticket')
        expect(deleteButton).toBeEnabled()
    })

    test('the quill sidebar confirms a delete in a quill dialog', () => {
        jest.mocked(useFeatureFlag).mockReturnValue(true)
        jest.mocked(useTicketSidebar).mockReturnValue({
            ...sidebarState(),
            ticket: { id: 'ticket-1', ticket_number: 42, status: 'open', channel_source: 'widget' } as Ticket,
        })

        const { container } = render(<TicketSidebar ticketId="ticket-1" />)
        fireEvent.click(container.querySelector('[data-attr="ticket-delete"]')!)

        expect(screen.getByText('Delete ticket #42?')).toBeInTheDocument()
        expect(document.querySelector('[data-attr="ticket-delete-confirm"]')).toHaveTextContent('Delete')
    })
})
