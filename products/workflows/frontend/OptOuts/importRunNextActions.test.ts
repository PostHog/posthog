import type { EmailDomainStatusApi } from 'products/integrations/frontend/generated/api.schemas'
import type { ImportStepItemApi, ProviderImportRunApi } from 'products/messaging/frontend/generated/api.schemas'

import { ImportedDomainSender } from './importedDomainRecords'
import { importNextActions } from './importRunNextActions'

const runWithItems = (items: ImportStepItemApi[]): ProviderImportRunApi =>
    ({
        id: 'run-1',
        provider: 'resend',
        status: 'completed',
        steps: [{ key: 'templates', label: 'Templates', status: 'completed', items }],
    }) as unknown as ProviderImportRunApi

const item = (url: string | null, status: ImportStepItemApi['status'] = 'created'): ImportStepItemApi => ({
    label: url ?? 'No link',
    status,
    url,
    notes: [],
})

const status = (verified: boolean): EmailDomainStatusApi => ({ verified }) as EmailDomainStatusApi

describe('importNextActions', () => {
    test.each<{
        name: string
        items: ImportStepItemApi[]
        domainSenders: ImportedDomainSender[]
        domainStatuses: Record<number, EmailDomainStatusApi> | null
        domainStatusesLoading?: boolean
        hasVerifiedSender: boolean | null
        expected: { key: string; to: string }[]
    }>([
        {
            name: 'links straight to the one domain and template it imported',
            items: [item('/workflows/library/templates/abc'), item('/cohorts/7')],
            domainSenders: [{ domain: 'mail.example.com', integrationId: 3 }],
            domainStatuses: { 3: status(false) },
            hasVerifiedSender: true,
            expected: [
                { key: 'verify-domain', to: '/workflows/channels/email/3' },
                { key: 'templates', to: '/workflows/library/templates/abc' },
                { key: 'contacts', to: '/cohorts/7' },
            ],
        },
        {
            name: 'sends a project with no verified sender to add one, and lists what came in',
            items: [
                item('/workflows/library/templates/a'),
                item('/workflows/library/templates/b', 'skipped'),
                item('/workflows/f1/workflow'),
                item('/workflows/opt-outs'),
            ],
            domainSenders: [],
            domainStatuses: null,
            hasVerifiedSender: false,
            expected: [
                { key: 'add-domain', to: '/workflows/channels' },
                { key: 'templates', to: '/workflows/library' },
                { key: 'workflows', to: '/workflows' },
                { key: 'opt-outs', to: '/workflows/opt-outs' },
            ],
        },
        {
            name: 'holds back the domain action until the statuses load',
            items: [],
            domainSenders: [{ domain: 'mail.example.com', integrationId: 3 }],
            domainStatuses: null,
            hasVerifiedSender: false,
            expected: [],
        },
        {
            name: 'waits for a domain whose status is still loading, beside statuses from an earlier run',
            items: [],
            domainSenders: [{ domain: 'news.example.com', integrationId: 4 }],
            domainStatuses: { 9: status(true) },
            domainStatusesLoading: true,
            hasVerifiedSender: false,
            expected: [],
        },
        {
            name: 'skips a domain whose status could not be read',
            items: [],
            domainSenders: [
                { domain: 'gone.example.com', integrationId: 3 },
                { domain: 'news.example.com', integrationId: 4 },
            ],
            domainStatuses: { 4: status(false) },
            hasVerifiedSender: true,
            expected: [{ key: 'verify-domain', to: '/workflows/channels/email/4' }],
        },
        {
            name: 'offers nothing for verified domains, failed items, or senders that are still loading',
            items: [item('/workflows/library/templates/a', 'failed'), item(null)],
            domainSenders: [{ domain: 'mail.example.com', integrationId: 3 }],
            domainStatuses: { 3: status(true) },
            hasVerifiedSender: null,
            expected: [],
        },
    ])(
        '$name',
        ({ items, domainSenders, domainStatuses, domainStatusesLoading = false, hasVerifiedSender, expected }) => {
            const actions = importNextActions({
                run: runWithItems(items),
                domainSenders,
                domainStatuses,
                domainStatusesLoading,
                hasVerifiedSender,
            })

            expect(actions.map(({ key, to }) => ({ key, to }))).toEqual(expected)
        }
    )
})
