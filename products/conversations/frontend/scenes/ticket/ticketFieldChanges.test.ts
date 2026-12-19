import type { Ticket } from '../../types'
import { changedTicketFields, type TicketFieldEdits } from './ticketFieldChanges'

describe('changedTicketFields tags', () => {
    const saved = { status: 'open', priority: 'medium', assignee: null, tags: ['billing', 'sdk'] } as unknown as Ticket
    const edits = (tags: string[]): TicketFieldEdits => ({
        status: null,
        priority: null,
        assignee: null,
        tags,
        snoozedUntil: null,
    })

    test.each<[string, string[], Record<string, unknown>]>([
        ['sends only an added tag, to add', ['billing', 'sdk', 'docs'], { tags: ['docs'], tags_mode: 'add' }],
        ['sends only a removed tag, to remove', ['billing'], { tags: ['sdk'], tags_mode: 'remove' }],
        ['sends the whole list when one save adds and removes', ['billing', 'docs'], { tags: ['billing', 'docs'] }],
        ['sends no tags when only their order changed', ['sdk', 'billing'], {}],
    ])('%s', (_name, tags, expected) => {
        expect(changedTicketFields(edits(tags), saved)).toEqual(expected)
    })
})
