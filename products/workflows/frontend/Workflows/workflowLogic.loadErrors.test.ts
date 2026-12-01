import { waitFor } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import api from 'lib/api'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { HogFunctionTemplateType } from '~/types'

import { workflowLogic } from './workflowLogic'

describe('workflowLogic load errors', () => {
    let captureException: jest.SpyInstance

    beforeEach(() => {
        captureException = jest.spyOn(posthog, 'captureException').mockImplementation(() => undefined as any)
    })

    afterEach(() => {
        jest.restoreAllMocks()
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

    const templateIds = (logic: ReturnType<typeof workflowLogic.build>): string[] =>
        Object.keys(logic.values.hogFunctionTemplatesById).sort()

    const functionStep = (id: string, templateId: string): Record<string, unknown> => ({
        id,
        name: id,
        type: 'function',
        config: { template_id: templateId, inputs: {} },
    })

    it('keeps the template a step switched to when the template list answers after it', async () => {
        let answerList: () => void = () => {}
        const listAnswered = new Promise<void>((resolve) => (answerList = resolve))
        let templateFetches = 0
        useMocks({
            get: {
                '/api/environments/:team_id/hog_flows/:id/': {
                    id: 'slack-workflow',
                    name: 'Slack',
                    actions: [functionStep('slack', 'template-slack')],
                },
                '/api/projects/:team_id/hog_function_templates/': async () => {
                    await listAnswered
                    return [200, { results: [{ id: 'template-slack', name: 'Slack' }], count: 2 }]
                },
                '/api/projects/:team_id/hog_function_templates/template-posthog-slack-dm-team-member/': () => {
                    templateFetches += 1
                    return templateFetches === 1
                        ? [200, { id: 'template-posthog-slack-dm-team-member', name: 'Message team member on Slack' }]
                        : [500, { detail: 'Server error' }]
                },
            },
            patch: {
                '/api/environments/:team_id/hog_flows/:id/': () => new Promise(() => {}),
            },
        })
        initKeaTests()
        const logic = workflowLogic({ id: 'slack-workflow' })
        logic.mount()
        await waitFor(() => expect(logic.values.workflow.actions).toHaveLength(1))

        const slackStep = logic.values.workflow.actions[0]
        logic.actions.setWorkflowAction('slack', {
            ...slackStep,
            config: { template_id: 'template-posthog-slack-dm-team-member', inputs: {} },
        } as typeof slackStep)
        await waitFor(() => expect(templateIds(logic)).toEqual(['template-posthog-slack-dm-team-member']))
        answerList()

        await waitFor(() =>
            expect(templateIds(logic)).toEqual(['template-posthog-slack-dm-team-member', 'template-slack'])
        )
    })

    it('keeps both templates when two steps switch to templates the list leaves out', async () => {
        const answers: Record<string, (template: HogFunctionTemplateType) => void> = {}
        jest.spyOn(api.hogFunctions, 'getTemplate').mockImplementation(
            (id: string) => new Promise((resolve) => (answers[id] = resolve))
        )
        useMocks({
            get: {
                '/api/environments/:team_id/hog_flows/:id/': {
                    id: 'two-step-workflow',
                    name: 'Two steps',
                    actions: [functionStep('first', 'template-slack'), functionStep('second', 'template-slack')],
                },
                '/api/projects/:team_id/hog_function_templates/': {
                    results: [{ id: 'template-slack', name: 'Slack' }],
                    count: 3,
                },
            },
            patch: {
                '/api/environments/:team_id/hog_flows/:id/': () => new Promise(() => {}),
            },
        })
        initKeaTests()
        const logic = workflowLogic({ id: 'two-step-workflow' })
        logic.mount()
        await waitFor(() => expect(templateIds(logic)).toEqual(['template-slack']))
        await waitFor(() => expect(logic.values.workflow.actions).toHaveLength(2))

        const [first, second] = logic.values.workflow.actions
        logic.actions.setWorkflowAction('first', {
            ...first,
            config: { template_id: 'template-posthog-slack-dm-team-member', inputs: {} },
        } as typeof first)
        logic.actions.setWorkflowAction('second', {
            ...second,
            config: { template_id: 'template-native-push', inputs: {} },
        } as typeof second)
        await waitFor(() => expect(Object.keys(answers)).toHaveLength(2))
        for (const [id, answer] of Object.entries(answers)) {
            answer({ id, name: id } as HogFunctionTemplateType)
        }

        await waitFor(() =>
            expect(templateIds(logic)).toEqual([
                'template-native-push',
                'template-posthog-slack-dm-team-member',
                'template-slack',
            ])
        )
    })

    it('keeps a step loading while its template is on the way, and checks a step whose template arrived', async () => {
        let answerSlackDm: () => void = () => {}
        const slackDmAnswered = new Promise<void>((resolve) => (answerSlackDm = resolve))
        useMocks({
            get: {
                '/api/environments/:team_id/hog_flows/:id/': {
                    id: 'two-step-workflow',
                    name: 'Two steps',
                    actions: [functionStep('first', 'template-slack'), functionStep('second', 'template-slack')],
                },
                '/api/projects/:team_id/hog_function_templates/': {
                    results: [{ id: 'template-slack', name: 'Slack' }],
                    count: 3,
                },
                '/api/projects/:team_id/hog_function_templates/template-native-push/': {
                    id: 'template-native-push',
                    name: 'Push notification',
                    inputs_schema: [{ key: 'title', type: 'string', label: 'Title', required: true }],
                },
                '/api/projects/:team_id/hog_function_templates/template-posthog-slack-dm-team-member/': async () => {
                    await slackDmAnswered
                    return [200, { id: 'template-posthog-slack-dm-team-member', name: 'Message team member on Slack' }]
                },
            },
            patch: {
                '/api/environments/:team_id/hog_flows/:id/': () => new Promise(() => {}),
            },
        })
        initKeaTests()
        const logic = workflowLogic({ id: 'two-step-workflow' })
        logic.mount()
        await waitFor(() => expect(templateIds(logic)).toEqual(['template-slack']))
        await waitFor(() => expect(logic.values.workflow.actions).toHaveLength(2))

        const [first, second] = logic.values.workflow.actions
        logic.actions.setWorkflowAction('first', {
            ...first,
            config: { template_id: 'template-posthog-slack-dm-team-member', inputs: {} },
        } as typeof first)
        logic.actions.setWorkflowAction('second', {
            ...second,
            config: { template_id: 'template-native-push', inputs: {} },
        } as typeof second)
        await waitFor(() => expect(templateIds(logic)).toEqual(['template-native-push', 'template-slack']))

        expect(logic.values.actionValidationErrorsById.first?.errors?._template_id).toBeUndefined()
        expect(logic.values.actionValidationErrorsById.second?.errors).toHaveProperty('title')
        answerSlackDm()
        await waitFor(() =>
            expect(templateIds(logic)).toEqual([
                'template-native-push',
                'template-posthog-slack-dm-team-member',
                'template-slack',
            ])
        )
    })

    it('marks a step whose template does not exist while another lookup runs, and asks for each template once', async () => {
        let answerSlackDm: () => void = () => {}
        const slackDmAnswered = new Promise<void>((resolve) => (answerSlackDm = resolve))
        let slackDmFetches = 0
        useMocks({
            get: {
                '/api/environments/:team_id/hog_flows/:id/': {
                    id: 'three-step-workflow',
                    name: 'Three steps',
                    actions: [
                        functionStep('first', 'template-slack'),
                        functionStep('second', 'template-slack'),
                        functionStep('third', 'template-slack'),
                    ],
                },
                '/api/projects/:team_id/hog_function_templates/': {
                    results: [{ id: 'template-slack', name: 'Slack' }],
                    count: 3,
                },
                '/api/projects/:team_id/hog_function_templates/template-gone/': () => [404, { detail: 'Not found.' }],
                '/api/projects/:team_id/hog_function_templates/template-posthog-slack-dm-team-member/': async () => {
                    slackDmFetches += 1
                    await slackDmAnswered
                    return [200, { id: 'template-posthog-slack-dm-team-member', name: 'Message team member on Slack' }]
                },
            },
            patch: {
                '/api/environments/:team_id/hog_flows/:id/': () => new Promise(() => {}),
            },
        })
        initKeaTests()
        const logic = workflowLogic({ id: 'three-step-workflow' })
        logic.mount()
        await waitFor(() => expect(templateIds(logic)).toEqual(['template-slack']))
        await waitFor(() => expect(logic.values.workflow.actions).toHaveLength(3))

        const switchStep = (id: string, templateId: string): void => {
            const step = logic.values.workflow.actions.find((action) => action.id === id)!
            logic.actions.setWorkflowAction(id, {
                ...step,
                config: { template_id: templateId, inputs: {} },
            } as typeof step)
        }
        switchStep('first', 'template-posthog-slack-dm-team-member')
        switchStep('second', 'template-gone')
        switchStep('third', 'template-posthog-slack-dm-team-member')

        await waitFor(() =>
            expect(logic.values.actionValidationErrorsById.second?.errors?._template_id).toEqual('Template not found')
        )
        expect(logic.values.actionValidationErrorsById.first?.errors?._template_id).toBeUndefined()
        answerSlackDm()
        await waitFor(() =>
            expect(templateIds(logic)).toEqual(['template-posthog-slack-dm-team-member', 'template-slack'])
        )
        expect(slackDmFetches).toEqual(1)
    })

    it('loads the template of a staged draft step when the template list answers first', async () => {
        let answerWorkflow: () => void = () => {}
        const workflowAnswered = new Promise<void>((resolve) => (answerWorkflow = resolve))
        let catalogRequests = 0
        useMocks({
            get: {
                '/api/environments/:team_id/hog_flows/:id/': async () => {
                    await workflowAnswered
                    return [
                        200,
                        {
                            id: 'active-slack-workflow',
                            name: 'Slack',
                            status: 'active',
                            actions: [functionStep('slack', 'template-slack')],
                            draft: { actions: [functionStep('slack', 'template-posthog-slack-dm-team-member')] },
                        },
                    ]
                },
                '/api/projects/:team_id/hog_function_templates/': () => {
                    catalogRequests += 1
                    return catalogRequests === 1
                        ? [200, { results: [{ id: 'template-slack', name: 'Slack' }], count: 2 }]
                        : new Promise(() => {})
                },
                '/api/projects/:team_id/hog_function_templates/template-posthog-slack-dm-team-member/': {
                    id: 'template-posthog-slack-dm-team-member',
                    name: 'Message team member on Slack',
                },
            },
        })
        initKeaTests()
        const logic = workflowLogic({ id: 'active-slack-workflow' })
        logic.mount()
        await waitFor(() => expect(templateIds(logic)).toEqual(['template-slack']))
        answerWorkflow()

        await waitFor(() =>
            expect(templateIds(logic)).toEqual(['template-posthog-slack-dm-team-member', 'template-slack'])
        )
    })

    it('keeps a step template that loaded when another step template fails to load', async () => {
        let answerWorkflow: () => void = () => {}
        const workflowAnswered = new Promise<void>((resolve) => (answerWorkflow = resolve))
        let catalogRequests = 0
        let answerSecondCatalog: () => void = () => {}
        const secondCatalogAnswered = new Promise<void>((resolve) => (answerSecondCatalog = resolve))
        let answerSlackDm: () => void = () => {}
        const slackDmAnswered = new Promise<void>((resolve) => (answerSlackDm = resolve))
        useMocks({
            get: {
                '/api/environments/:team_id/hog_flows/:id/': async () => {
                    await workflowAnswered
                    return [
                        200,
                        {
                            id: 'active-workflow',
                            name: 'Push and Slack',
                            status: 'active',
                            actions: [
                                functionStep('push', 'template-native-push'),
                                functionStep('slack', 'template-slack'),
                            ],
                            draft: {
                                actions: [
                                    functionStep('push', 'template-native-push'),
                                    functionStep('slack', 'template-posthog-slack-dm-team-member'),
                                ],
                            },
                        },
                    ]
                },
                '/api/projects/:team_id/hog_function_templates/': async () => {
                    catalogRequests += 1
                    if (catalogRequests > 1) {
                        await secondCatalogAnswered
                    }
                    return [200, { results: [{ id: 'template-slack', name: 'Slack' }], count: 3 }]
                },
                '/api/projects/:team_id/hog_function_templates/template-native-push/': {
                    id: 'template-native-push',
                    name: 'Push notification',
                },
                '/api/projects/:team_id/hog_function_templates/template-posthog-slack-dm-team-member/': async () => {
                    await slackDmAnswered
                    return [503, { detail: 'Service unavailable' }]
                },
            },
        })
        initKeaTests()
        const logic = workflowLogic({ id: 'active-workflow' })
        logic.mount()
        await waitFor(() => expect(templateIds(logic)).toEqual(['template-slack']))
        answerWorkflow()

        await waitFor(() => expect(templateIds(logic)).toEqual(['template-native-push', 'template-slack']))
        expect(logic.values.hogFunctionTemplateIdsLoading).toEqual(['template-posthog-slack-dm-team-member'])
        answerSlackDm()

        await waitFor(() => expect(logic.values.hogFunctionTemplateIdsLoading).toEqual([]))
        expect(logic.values.hogFunctionTemplateLoading('template-native-push')).toBe(true)
        answerSecondCatalog()

        await waitFor(() =>
            expect(logic.values.hogFunctionTemplateLoading('template-posthog-slack-dm-team-member')).toBe(false)
        )
        expect(logic.values.hogFunctionTemplateLoading('template-native-push')).toBe(false)
        expect(templateIds(logic)).toEqual(['template-native-push', 'template-slack'])
    })
})
