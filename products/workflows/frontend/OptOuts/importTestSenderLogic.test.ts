import { expectLogic } from 'kea-test-utils'

import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import type { ImportStepItemApi, ProviderImportRunApi } from 'products/messaging/frontend/generated/api.schemas'

import { importTestSenderLogic, importedTestSenderTemplateIds } from './importTestSenderLogic'

const run = (onTestSender: number, items: ImportStepItemApi[]): ProviderImportRunApi =>
    ({
        id: 'run-1',
        provider: 'customerio',
        status: 'completed',
        steps: [
            {
                key: 'transactional',
                label: 'Transactional messages',
                status: 'completed',
                counts: onTestSender
                    ? [{ key: 'on_test_sender', label: 'On the test sender', value: onTestSender }]
                    : [],
                items,
            },
        ],
    }) as unknown as ProviderImportRunApi

const item = (url: string | null, status: ImportStepItemApi['status'] = 'created'): ImportStepItemApi => ({
    label: url ?? 'No link',
    status,
    url,
    notes: [],
})

describe('importedTestSenderTemplateIds', () => {
    test.each([
        [
            'the created templates of a step with templates on the test sender',
            2,
            [item(null, 'failed'), item('/workflows/library/templates/abc'), item('/workflows/library/templates/def')],
            ['abc', 'def'],
        ],
        ['nothing when no template went on the test sender', 0, [item('/workflows/library/templates/abc')], []],
        ['nothing when the only template was skipped', 1, [item('/workflows/library/templates/abc', 'skipped')], []],
    ])('picks %s', (_, onTestSender, items, expected) => {
        expect(importedTestSenderTemplateIds(run(onTestSender, items))).toEqual(expected)
    })
})

describe('importTestSenderLogic', () => {
    let sendBodies: Record<string, unknown>[]
    let logic: ReturnType<typeof importTestSenderLogic.build>

    const template = (id: string, sendsFromTestSender: boolean, subject: string): Record<string, unknown> => ({
        id,
        sends_from_test_sender: sendsFromTestSender,
        content: { templating: 'liquid', email: { subject, html: '<p>{{ variables.name }}</p>' } },
    })

    beforeEach(() => {
        sendBodies = []
        useMocks({
            get: {
                '/api/projects/:team_id/messaging_templates/moved/': () => [200, template('moved', false, 'Hi')],
                '/api/projects/:team_id/messaging_templates/still/': () => [
                    200,
                    template('still', true, '{{ variables.subject }}'),
                ],
            },
            post: {
                '/api/projects/:team_id/messaging_templates/:id/send/': async ({ request, params }) => {
                    sendBodies.push({ id: params.id, ...((await request.json()) as Record<string, unknown>) })
                    return [202, { message_id: 'm-1', replayed: false }]
                },
            },
        })
        initKeaTests()
        userLogic.mount()
    })

    afterEach(() => {
        logic?.unmount()
    })

    it('sends the test from a template still on the test sender, filling the variables it reads', async () => {
        logic = importTestSenderLogic({ templateIds: ['moved', 'still'] })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.testSenderTemplateId).toEqual('still')

        await expectLogic(logic, () => logic.actions.sendTest()).toFinishAllListeners()

        expect(sendBodies).toEqual([
            {
                id: 'still',
                to: userLogic.values.user?.email,
                message_data: { subject: 'Test subject', name: 'Test name' },
            },
        ])
        expect(logic.values.result).toEqual({ sentTo: userLogic.values.user?.email })
    })

    it('sends nothing once the template moved to a verified domain after the card loaded', async () => {
        let stillOnTestSender = true
        useMocks({
            get: {
                '/api/projects/:team_id/messaging_templates/still/': () => [
                    200,
                    template('still', stillOnTestSender, 'Hi'),
                ],
            },
        })
        logic = importTestSenderLogic({ templateIds: ['still'] })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.testSenderTemplateId).toEqual('still')
        stillOnTestSender = false

        await expectLogic(logic, () => logic.actions.sendTest()).toFinishAllListeners()

        expect(sendBodies).toEqual([])
        expect(logic.values.result).toEqual({
            error: 'This template now sends from your verified domain, so no test was sent.',
        })
        expect(logic.values.testSenderTemplateId).toBeNull()
    })

    it('finds nothing once every imported template has moved to a verified domain', async () => {
        logic = importTestSenderLogic({ templateIds: ['moved'] })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.testSenderTemplateId).toBeNull()
    })
})
