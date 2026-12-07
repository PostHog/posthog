import { expectLogic } from 'kea-test-utils'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { recipientsLogic } from './recipientsLogic'

const LONG_EMAIL = `${'a'.repeat(501)}@example.com`

describe('recipientsLogic', () => {
    let lookups: string[][]

    beforeEach(() => {
        lookups = []
        // Like the server, each lookup rejects the whole batch when one identifier is over 512 code points.
        const lookup =
            (result: (identifier: string) => Record<string, unknown>) =>
            ({ request }: { request: Request }): [number, unknown] => {
                const identifiers = new URL(request.url).searchParams.getAll('identifiers')
                lookups.push(identifiers)
                if (identifiers.some((identifier) => Array.from(identifier).length > 512)) {
                    return [400, { attr: 'identifiers', detail: 'Ensure this field has no more than 512 characters.' }]
                }
                return [
                    200,
                    { count: identifiers.length, next: null, previous: null, results: identifiers.map(result) },
                ]
            }
        useMocks({
            get: {
                '/api/projects/:team_id/persons/': {
                    count: 2,
                    next: null,
                    results: [
                        { uuid: 'p1', name: 'Ada', properties: { email: 'ada@example.com' }, last_seen_at: null },
                        { uuid: 'p2', name: 'Long', properties: { email: LONG_EMAIL }, last_seen_at: null },
                    ],
                },
                '/api/projects/:team_id/messaging_preferences/opt_outs/': lookup((identifier) => ({
                    identifier,
                    preferences: { $all: 'OPTED_OUT' },
                })),
                '/api/projects/:team_id/messaging_suppressions/suppressions/': lookup((identifier) => ({
                    identifier,
                    suppressed: true,
                })),
            },
        })
        initKeaTests()
    })

    it('leaves an address over 512 code points out of the lookups, so only its row shows no status', async () => {
        const logic = recipientsLogic()
        logic.mount()

        await expectLogic(logic).toFinishAllListeners()

        const recipients = logic.values.recipients
        expect([
            recipients?.status === 'ready' ? recipients.recipients.map((row) => [row.name, row.status]) : recipients,
            lookups,
        ]).toEqual([
            [
                ['Ada', { optedOutOfAll: true, suppressed: true }],
                ['Long', { optedOutOfAll: null, suppressed: null }],
            ],
            [['ada@example.com'], ['ada@example.com']],
        ])
    })
})
