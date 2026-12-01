import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { workflowLogic } from './workflowLogic'

describe('workflowLogic load errors', () => {
    let captureException: jest.SpyInstance

    beforeEach(() => {
        captureException = jest.spyOn(posthog, 'captureException').mockImplementation(() => undefined as any)
    })

    afterEach(() => {
        captureException.mockRestore()
    })

    it.each([
        { status: 404, reported: false },
        { status: 500, reported: true },
    ])('a $status loading the workflow is reported: $reported', async ({ status, reported }) => {
        useMocks({
            get: {
                '/api/environments/:team_id/hog_flows/:id/': () => [status, { detail: 'Not found.' }],
                '/api/projects/:team_id/hog_function_templates/': { results: [], count: 0 },
            },
        })
        initKeaTests()
        const logic = workflowLogic({ id: 'deleted-workflow' })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadWorkflowFailure']).toMatchValues({ originalWorkflow: null })

        expect(captureException).toHaveBeenCalledTimes(reported ? 1 : 0)
    })

    it('loads a step template that the template list leaves out', async () => {
        useMocks({
            get: {
                '/api/environments/:team_id/hog_flows/:id/': {
                    id: 'push-workflow',
                    name: 'Push',
                    actions: [
                        {
                            id: 'push',
                            type: 'function_push',
                            config: { template_id: 'template-native-push', inputs: {} },
                        },
                    ],
                },
                '/api/projects/:team_id/hog_function_templates/': {
                    results: [{ id: 'template-webhook', name: 'Webhook' }],
                    count: 2,
                },
                '/api/projects/:team_id/hog_function_templates/template-native-push/': {
                    id: 'template-native-push',
                    name: 'Push notification',
                },
            },
        })
        initKeaTests()
        const logic = workflowLogic({ id: 'push-workflow' })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadMissingHogFunctionTemplatesSuccess'])

        expect(Object.keys(logic.values.hogFunctionTemplatesById).sort()).toEqual([
            'template-native-push',
            'template-webhook',
        ])
    })

    it('keeps the template a step switched to when the template list answers after it', async () => {
        let answerList: () => void = () => {}
        const listAnswered = new Promise<void>((resolve) => (answerList = resolve))
        useMocks({
            get: {
                '/api/environments/:team_id/hog_flows/:id/': {
                    id: 'slack-workflow',
                    name: 'Slack',
                    actions: [
                        {
                            id: 'slack',
                            type: 'function',
                            config: { template_id: 'template-slack', inputs: {} },
                        },
                    ],
                },
                '/api/projects/:team_id/hog_function_templates/': async () => {
                    await listAnswered
                    return [200, { results: [{ id: 'template-slack', name: 'Slack' }], count: 2 }]
                },
                '/api/projects/:team_id/hog_function_templates/template-posthog-slack-dm-team-member/': {
                    id: 'template-posthog-slack-dm-team-member',
                    name: 'Message team member on Slack',
                },
            },
            patch: {
                '/api/environments/:team_id/hog_flows/:id/': () => new Promise(() => {}),
            },
        })
        initKeaTests()
        const logic = workflowLogic({ id: 'slack-workflow' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

        const slackStep = logic.values.workflow.actions.find((action) => action.id === 'slack')!
        logic.actions.setWorkflowAction('slack', {
            ...slackStep,
            config: { template_id: 'template-posthog-slack-dm-team-member', inputs: {} },
        } as typeof slackStep)
        await expectLogic(logic).toDispatchActions(['loadMissingHogFunctionTemplatesSuccess'])
        answerList()

        await expectLogic(logic)
            .toDispatchActions(['loadHogFunctionTemplatesByIdSuccess', 'loadMissingHogFunctionTemplatesSuccess'])
            .toMatchValues({
                hogFunctionTemplatesById: expect.objectContaining({
                    'template-posthog-slack-dm-team-member': expect.objectContaining({
                        name: 'Message team member on Slack',
                    }),
                }),
            })
    })
})
