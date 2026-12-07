import type { TransactionalEmailStatsRowApi } from 'products/messaging/frontend/generated/api.schemas'

import { DomainVolumeState, domainSends } from './domainVolumeLogic'

const ROW: TransactionalEmailStatsRowApi = {
    key: 'mail.example.com',
    label: 'mail.example.com',
    template_id: null,
    code_email_id: null,
    sent: 30,
    delivered: 24,
    bounced: 3,
    complained: 0,
    opened: 10,
    clicked: 2,
    failed: 3,
}

const ready = (capped: boolean): DomainVolumeState => ({ status: 'ready', byDomain: { [ROW.key]: ROW }, capped })

describe('domainSends', () => {
    it.each<[string, DomainVolumeState | null, string, number | null]>([
        ['every send of a listed domain, failed ones included', ready(false), 'mail.example.com', 30],
        ['a listed domain whatever its case', ready(true), 'Mail.Example.com', 30],
        ['zero for a domain missing from a full list', ready(false), 'quiet.example.com', 0],
        ['nothing for a domain missing from a capped list', ready(true), 'quiet.example.com', null],
        ['nothing while the counts are unknown', { status: 'error' }, 'mail.example.com', null],
        ['nothing before the counts load', null, 'mail.example.com', null],
    ])('reports %s', (_, volume, domain, expected) => {
        expect(domainSends(volume, domain)).toBe(expected)
    })
})
