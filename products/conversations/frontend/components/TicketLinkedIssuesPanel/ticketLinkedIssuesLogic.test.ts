import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { TicketExternalReferenceApi } from '../../generated/api.schemas'
import { ticketLinkedIssuesLogic } from './ticketLinkedIssuesLogic'

const TICKET_ID = 'ticket-1'
const REFERENCES_URL = `/api/projects/:team_id/conversations/tickets/${TICKET_ID}/external_references/`

function makeReference(id: string, externalId: string): TicketExternalReferenceApi {
    return {
        id,
        provider: 'github',
        integration_id: 1,
        external_id: externalId,
        url: `https://github.com/acme/${externalId.replace('#', '/issues/')}`,
        title: 'Checkout fails',
        created_at: '2026-01-01T00:00:00Z',
    }
}

describe('ticketLinkedIssuesLogic', () => {
    let logic: ReturnType<typeof ticketLinkedIssuesLogic.build>
    const existing = makeReference('ref-1', 'web#42')

    beforeEach(async () => {
        useMocks({
            get: { [REFERENCES_URL]: () => [200, [existing]] },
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
})
