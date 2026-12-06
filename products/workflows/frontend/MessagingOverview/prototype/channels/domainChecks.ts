// PROTOTYPE (throwaway): the SPF, DKIM, DMARC and Mail-from checks of an email domain. A verified domain passed
// them at verification. Live per-record checks come from AWS SES, which this environment may not reach, so an
// unverified domain shows prototype states and every card that shows them says so.
import type { EmailIntegrationDomainGroupedType, IntegrationType } from '~/types'

export type DnsCheckKey = 'spf' | 'dkim' | 'dmarc' | 'mail_from'
export type DnsCheckState = 'pass' | 'pending' | 'missing'

export interface DnsCheck {
    key: DnsCheckKey
    label: string
    state: DnsCheckState
}

export interface DnsRecordRow {
    check: DnsCheckKey
    type: 'TXT' | 'CNAME' | 'MX'
    host: string
    value: string
}

export const CHECK_LABELS: Record<DnsCheckKey, string> = {
    spf: 'SPF',
    dkim: 'DKIM',
    dmarc: 'DMARC',
    mail_from: 'Mail-from',
}

export function isDomainVerified(group: EmailIntegrationDomainGroupedType): boolean {
    return group.integrations.length > 0 && group.integrations.every((integration) => isVerified(integration))
}

function isVerified(integration: IntegrationType): boolean {
    return integration.config?.verified === true
}

export function domainChecks(group: EmailIntegrationDomainGroupedType): DnsCheck[] {
    const verified = isDomainVerified(group)
    return (['spf', 'dkim', 'dmarc', 'mail_from'] as DnsCheckKey[]).map((key) => ({
        key,
        label: CHECK_LABELS[key],
        state: verified ? 'pass' : key === 'dmarc' ? 'missing' : 'pending',
    }))
}

function token(domain: string, salt: number): string {
    let value = salt
    for (const char of domain) {
        value = (value * 33 + char.charCodeAt(0)) >>> 0
    }
    return value.toString(36).padStart(7, 'x').slice(0, 7)
}

/** Sample records in the shape SES asks for, so the copy flow can be tried. The real values come from SES. */
export function dnsRecordsFor(domain: string): DnsRecordRow[] {
    return [
        { check: 'spf', type: 'TXT', host: `mail.${domain}`, value: 'v=spf1 include:amazonses.com ~all' },
        ...[1, 2, 3].map(
            (index): DnsRecordRow => ({
                check: 'dkim',
                type: 'CNAME',
                host: `${token(domain, index)}._domainkey.${domain}`,
                value: `${token(domain, index)}.dkim.amazonses.com`,
            })
        ),
        { check: 'dmarc', type: 'TXT', host: `_dmarc.${domain}`, value: 'v=DMARC1; p=none;' },
        { check: 'mail_from', type: 'MX', host: `mail.${domain}`, value: '10 feedback-smtp.us-east-1.amazonses.com' },
    ]
}
