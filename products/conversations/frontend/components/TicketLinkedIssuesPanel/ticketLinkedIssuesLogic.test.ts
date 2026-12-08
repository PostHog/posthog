import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { TicketExternalReferenceApi, TicketExternalReferenceStatusApi } from '../../generated/api.schemas'
import { ticketLinkedIssuesLogic } from './ticketLinkedIssuesLogic'

const TICKET_ID = 'ticket-1'
const REFERENCES_URL = `/api/projects/:team_id/conversations/tickets/${TICKET_ID}/external_references/`
const STATUSES_URL = `${REFERENCES_URL}statuses/`

function makeReference(id: string, externalId: string): TicketExternalReferenceApi {
    return {
        id,
        provider: 'github',
        external_id: externalId,
        url: `https://github.com/acme/${externalId.replace('#', '/issues/')}`,
        title: 'Checkout fails',
        created_at: '2026-01-01T00:00:00Z',
        resource_type: 'issue',
        shared_with_customer: false,
    }
}

describe('ticketLinkedIssuesLogic', () => {
    let logic: ReturnType<typeof ticketLinkedIssuesLogic.build>
    const existing = makeReference('ref-1', 'web#42')
    const existingStatus: TicketExternalReferenceStatusApi = {
        reference_id: 'ref-1',
        category: 'open',
        label: 'Open',
        pull_requests: [],
    }

    beforeEach(async () => {
        useMocks({
            get: { [REFERENCES_URL]: () => [200, [existing]], [STATUSES_URL]: () => [200, [existingStatus]] },
            post: { [REFERENCES_URL]: () => [200, existing] },
        })
        initKeaTests()
        logic = ticketLinkedIssuesLogic({ ticketId: TICKET_ID })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    })

    afterEach(() => {
        logic.unmount()
    })

    it('keeps one row when the issue was already linked, and drops it on unlink', async () => {
        await logic.asyncActions.linkIssue({
            integrationId: 1,
            link: { repository: 'web', number: 42 },
            title: 'Checkout fails',
        })
        expect(logic.values.references?.map((reference) => reference.id)).toEqual(['ref-1'])

        useMocks({ delete: { [`${REFERENCES_URL}:reference_id/`]: () => [204] } })
        await logic.asyncActions.unlinkIssue('ref-1')
        expect(logic.values.references).toEqual([])
    })

    it('keeps the error of a failed create so the dialog stays open, and keeps the list', async () => {
        useMocks({ post: { [REFERENCES_URL]: () => [400, { detail: 'The tracker did not create the issue.' }] } })
        await logic.asyncActions.createIssue({ integrationId: 1, create: { title: 'Checkout fails' } })
        expect(logic.values.saveError).toMatchObject({ detail: 'The tracker did not create the issue.' })
        expect(logic.values.references).toEqual([existing])
        expect(logic.values.saving).toBe(false)
    })

    it('reads the statuses again after a new link, and keeps the shown ones when that read fails', async () => {
        expect(logic.values.statusByReferenceId).toEqual({ 'ref-1': existingStatus })

        const added = makeReference('ref-2', 'web#43')
        const addedStatus: TicketExternalReferenceStatusApi = {
            ...existingStatus,
            reference_id: 'ref-2',
            label: 'Closed',
        }
        useMocks({
            get: { [STATUSES_URL]: () => [200, [existingStatus, addedStatus]] },
            post: { [REFERENCES_URL]: () => [201, added] },
        })
        await logic.asyncActions.linkIssue({ integrationId: 1, link: { repository: 'web', number: 43 }, title: '' })
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.statusByReferenceId).toEqual({ 'ref-1': existingStatus, 'ref-2': addedStatus })

        useMocks({ get: { [STATUSES_URL]: () => [500, { detail: 'The tracker is down.' }] } })
        logic.actions.loadStatuses()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.statusByReferenceId).toEqual({ 'ref-1': existingStatus, 'ref-2': addedStatus })
        expect(logic.values.references).toEqual([existing, added])
    })

    it('keeps the order of the links when one is shared with the customer', async () => {
        const second = makeReference('ref-2', 'web#43')
        logic.actions.loadReferencesSuccess([existing, second])
        useMocks({
            patch: { [`${REFERENCES_URL}:reference_id/`]: () => [200, { ...existing, shared_with_customer: true }] },
        })

        await logic.asyncActions.setSharedWithCustomer('ref-1', true)

        expect(logic.values.references?.map((reference) => [reference.id, reference.shared_with_customer])).toEqual([
            ['ref-1', true],
            ['ref-2', false],
        ])
        expect(logic.values.saving).toBe(false)
    })
})
