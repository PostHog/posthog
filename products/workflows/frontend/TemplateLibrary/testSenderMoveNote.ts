/** Where an email on the PostHog test sender moves once a domain is verified. */
export function testSenderMoveNote(fromAddress: string | undefined): string {
    const domain = fromAddress?.includes('@') ? fromAddress.slice(fromAddress.lastIndexOf('@') + 1).trim() : ''
    // A templated address only resolves at send time, so it names no domain here.
    return domain && !domain.includes('{')
        ? `Once you verify ${domain}, this email moves to it.`
        : 'Once you verify a sending domain, this email moves to it.'
}
