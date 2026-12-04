import { type PersonPropType, pickBestPersonDistinctId } from 'products/persons/frontend/person-utils'

import type { Ticket } from '../../types'

// Email tickets store the sender address as distinct_id, and the backend can match the person
// by their email property instead, so that address need not be one of the person's distinct_ids.
export function personDistinctIdForTicket(ticket: Ticket): string {
    const personDistinctIds = ticket.person?.distinct_ids
    if (!personDistinctIds?.length || personDistinctIds.includes(ticket.distinct_id)) {
        return ticket.distinct_id
    }
    return pickBestPersonDistinctId(personDistinctIds) ?? ticket.distinct_id
}

/** The ticket's customer as a person, with anonymous traits filling in properties the person lacks. */
export function ticketPerson(ticket: Ticket): PersonPropType {
    if (!ticket.person) {
        return { distinct_id: ticket.distinct_id, properties: ticket.anonymous_traits || {} }
    }
    return {
        id: ticket.person.id,
        distinct_id: personDistinctIdForTicket(ticket),
        distinct_ids: ticket.person.distinct_ids,
        properties: { ...ticket.anonymous_traits, ...ticket.person.properties },
    }
}
