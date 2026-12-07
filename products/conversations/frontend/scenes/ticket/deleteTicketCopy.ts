/** Both delete confirmations, the LemonUI dialog and the quill one, show this title and description. */
export function deleteTicketTitle(ticketNumber: number): string {
    return `Delete ticket #${ticketNumber}?`
}

export const DELETE_TICKET_DESCRIPTION =
    'The ticket and its messages disappear for your team and the customer right away, and are permanently deleted after 14 days. Messages already sent to Slack, Teams, email, or GitHub stay there.'
