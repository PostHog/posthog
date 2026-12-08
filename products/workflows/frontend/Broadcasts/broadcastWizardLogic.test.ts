import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { act, cleanup, render, waitFor } from '@testing-library/react'
import { decodeParams, router } from 'kea-router'
import { getRouterContext } from 'kea-router/lib/router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'
import { createElement } from 'react'

import { dayjs } from 'lib/dayjs'
import { integrationsLogic } from 'lib/integrations/integrationsLogic'
import { emailTemplaterLogic } from 'scenes/hog-functions/email-templater/emailTemplaterLogic'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { AnyPropertyFilter, PropertyFilterType, PropertyOperator } from '~/types'

import type {
    BlastRadiusApi,
    HogFlowApi,
    HogFlowEmailSendingRateLimitApi,
} from 'products/workflows/frontend/generated/api.schemas'

import { draftMessage } from '../MessageAudience/messageDrafts'
import { urlForNewBroadcastWithAudience } from './broadcastAudiencePrefill'
import { broadcastTestSendLogic } from './broadcastTestSendLogic'
import {
    DEFAULT_BROADCAST_EMAIL,
    DEFAULT_BROADCAST_PUSH,
    DELETED_SENDER_ERROR,
    broadcastWizardLogic,
    getBroadcastTemplatingErrors,
    rateLimitNeededForAudience,
    remainingSendDuration,
} from './broadcastWizardLogic'

const LOCAL_AUDIENCE: AnyPropertyFilter[] = [
    { key: 'plan', value: ['pro'], operator: PropertyOperator.Exact, type: PropertyFilterType.Person },
]

function savedBroadcast(overrides: { name: string; subject: string; updatedAt: string }): HogFlowApi {
    return {
        id: 'broadcast-1',
        name: overrides.name,
        version: 1,
        status: 'draft',
        created_at: '2026-01-01T00:00:00Z',
        created_by: { id: 1, uuid: 'user-1', email: 'user@example.com', type: 'human', hedgehog_config: null },
        updated_at: overrides.updatedAt,
        last_run: null,
        warnings: [],
        trigger: { type: 'batch', filters: { properties: [] } },
        conversion: null,
        email_sending_rate_limit: null,
        actions: [
            {
                id: 'trigger_node',
                name: 'Trigger',
                type: 'trigger',
                config: { type: 'batch', filters: { properties: [] } },
            },
            {
                id: 'email_node',
                name: 'Email',
                type: 'function_email',
                config: { inputs: { email: { value: { subject: overrides.subject } } } },
            },
        ],
        abort_action: null,
        billable_action_types: [],
        kind: 'broadcast',
        channels: ['email'],
        schedules: [],
        tags: [],
        user_access_level: 'editor',
        draft: null,
        draft_updated_at: null,
        action_redirects: null,
        email_sending_paused_at: null,
        email_sending_paused_reason: '',
        email_sending_paused_by: '',
        email_sending_pause_requires_support: false,
        email_sending_resumed_at: null,
    }
}

const { ToastContainer, toast } = jest.requireActual('react-toastify')

describe('broadcastWizardLogic', () => {
    let logic: ReturnType<typeof broadcastWizardLogic.build>
    let latest: HogFlowApi
    let releaseCreate: () => void
    let patchedSubjects: string[]
    let patchedTracking: unknown[]
    let patchedNames: string[]
    let patchedSenders: unknown[]
    let holdPatch: Promise<void> | null
    let onPatchStarted: (() => void) | null
    let failPatches: number

    beforeEach(() => {
        patchedSubjects = []
        patchedTracking = []
        patchedNames = []
        patchedSenders = []
        holdPatch = null
        onPatchStarted = null
        failPatches = 0
        const created = new Promise<void>((resolve) => {
            releaseCreate = resolve
        })
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/:id/': () => [200, latest],
                '/api/projects/:team_id/integrations/': {
                    results: [{ id: 1, kind: 'email', config: { verified: true } }],
                    count: 1,
                },
            },
            post: {
                '/api/projects/:team_id/hog_flows/user_blast_radius/': () => [200, { affected: 0, total: 0 }],
                '/api/projects/:team_id/hog_flows/new/invocations/': () => [
                    200,
                    { status: 'success', nextActionId: null, logs: [] },
                ],
                '/api/projects/:team_id/hog_flows/': async () => {
                    await created
                    return [201, savedBroadcast({ name: '', subject: '', updatedAt: '2026-09-24T10:00:00Z' })]
                },
            },
            patch: {
                '/api/projects/:team_id/hog_flows/:id/': async ({ request }) => {
                    const body = (await request.json()) as { actions?: any[]; name?: string }
                    if (!body.actions) {
                        patchedNames.push(body.name ?? '')
                        return [
                            200,
                            savedBroadcast({ name: body.name ?? '', subject: '', updatedAt: '2026-09-24T10:00:05Z' }),
                        ]
                    }
                    const emailConfig = body.actions.find((action) => action.type === 'function_email').config
                    const subject = emailConfig.inputs.email.value.subject
                    if (failPatches > 0) {
                        failPatches -= 1
                        return [500, { detail: 'Simulated outage' }]
                    }
                    patchedSubjects.push(subject)
                    patchedSenders.push(emailConfig.inputs.email.value.from)
                    patchedTracking.push(emailConfig.tracking_enabled)
                    onPatchStarted?.()
                    if (holdPatch) {
                        await holdPatch
                    }
                    return [200, savedBroadcast({ name: '', subject, updatedAt: '2026-09-24T10:00:05Z' })]
                },
            },
        })
        initKeaTests()
        logic = broadcastWizardLogic({ id: 'new' })
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
    })

    it('remembers a delivered test, for the address it went to, until the email changes', async () => {
        const testSend = broadcastTestSendLogic({ id: 'new' })
        testSend.mount()
        // Let the wizard fill its default sender first, which is an email change of its own.
        await expectLogic(logic).toFinishAllListeners()
        const sendTest = async (): Promise<void> => {
            testSend.actions.setRecipientEmail('reviewer@example.com')
            testSend.actions.sendTestEmail()
            // Edited while the send runs, which must not change who the card says got it.
            testSend.actions.setRecipientEmail('typo@example.com')
            await expectLogic(testSend).toDispatchActions(['sendTestEmailSuccess']).toFinishAllListeners()
        }

        await sendTest()
        expect(testSend.values.lastTestSentTo).toBe('reviewer@example.com')
        logic.actions.setEmail({ ...logic.values.email, subject: 'Changed after the test' })
        expect(testSend.values.lastTestSentTo).toBeNull()

        await sendTest()
        logic.actions.applyExternalEdit(
            savedBroadcast({ name: '', subject: 'Rewritten by the assistant', updatedAt: '2026-09-24T10:00:09Z' }),
            null
        )
        expect(testSend.values.lastTestSentTo).toBeNull()
        testSend.unmount()
    })

    it('prefills the audience, name and source from a link without creating a draft', async () => {
        const properties: AnyPropertyFilter[] = [
            { key: 'id', type: PropertyFilterType.Cohort, value: 7, operator: PropertyOperator.In },
        ]
        logic.unmount()
        router.actions.push(urlForNewBroadcastWithAudience({ properties, name: 'Fix shipped', source: 'cohort' }))
        logic = broadcastWizardLogic({ id: 'new' })
        logic.mount()

        await expectLogic(logic)
            .toDispatchActions(['prefillFromLink', 'loadBlastRadius'])
            .toNotHaveDispatchedActions(['ensureDraft'])
        expect(logic.values.audienceProperties).toEqual(properties)
        expect(logic.values.name).toEqual('Fix shipped')
        expect(logic.values.entrySource).toEqual('cohort')

        // A reload remounts the wizard from the same URL, and nothing was saved yet.
        logic.unmount()
        logic = broadcastWizardLogic({ id: 'new' })
        logic.mount()
        await expectLogic(logic).toDispatchActions(['prefillFromLink'])
        expect(logic.values.audienceProperties).toEqual(properties)
        expect(logic.values.name).toEqual('Fix shipped')
    })

    it.each([
        {
            link: 'a draft email and one verified sender',
            email: draftMessage({ kind: 'issue_fixed' }),
            verified: true,
            step: 'review',
        },
        {
            link: 'a draft email but no verified sender',
            email: draftMessage({ kind: 'issue_fixed' }),
            verified: false,
            step: 'content',
        },
        { link: 'no email', email: undefined, verified: true, step: 'content' },
        {
            link: 'an AI draft that arrives and one verified sender',
            email: undefined,
            verified: true,
            step: 'review',
            aiDraftBy: 'ai',
        },
        {
            link: 'an AI draft that falls back to an empty template',
            email: undefined,
            verified: true,
            step: 'content',
            aiDraftBy: 'template',
        },
        {
            link: 'an AI draft that arrives after the person edits the audience',
            email: undefined,
            verified: true,
            step: 'recipients',
            aiDraftBy: 'ai',
            editsAudience: true,
        },
    ])(
        'opens a link with $link on the $step step without creating a draft',
        async ({ email, verified, step, aiDraftBy, editsAudience }) => {
            const createDraft = jest.fn()
            useMocks({
                get: {
                    '/api/projects/:team_id/integrations/': {
                        results: [{ id: 1, kind: 'email', config: { verified } }],
                        count: 1,
                    },
                },
                post: {
                    '/api/projects/:team_id/hog_flows/': () => createDraft(),
                    '/api/projects/:team_id/workflow_email_drafts/': {
                        subject: aiDraftBy === 'ai' ? 'Written by the model' : '',
                        preheader: '',
                        html: aiDraftBy === 'ai' ? '<p>Hi there,</p>\n<p>Second paragraph.</p>' : '',
                        text: aiDraftBy === 'ai' ? 'Hi there,\n\nSecond paragraph.' : '',
                        generated_by: aiDraftBy ?? 'ai',
                        template_reason: aiDraftBy === 'template' ? 'model_error' : null,
                    },
                },
            })
            logic.unmount()
            router.actions.push(
                urlForNewBroadcastWithAudience({
                    properties: LOCAL_AUDIENCE,
                    source: 'error_tracking',
                    email,
                    draftSource: aiDraftBy ? { source: 'cohort', source_id: '7' } : undefined,
                })
            )
            logic = broadcastWizardLogic({ id: 'new' })
            logic.mount()
            integrationsLogic.mount()
            if (editsAudience) {
                logic.actions.stayOnRecipients()
            }

            await expectLogic(logic, () => {
                integrationsLogic.actions.loadIntegrations()
            }).toDispatchActions([editsAudience ? 'loadAiEmailDraftSuccess' : 'landOnStep'])
            if (aiDraftBy === 'ai') {
                // The applied draft starts a brand lookup, which must not outlive this test.
                await expectLogic(logic).toDispatchActions(['loadEmailBrandSuccess'])
            }

            expect(logic.values.currentStep).toEqual(step)
            expect(logic.values.email.subject).toEqual(
                aiDraftBy === 'ai' ? 'Written by the model' : (email?.subject ?? '')
            )
            expect(createDraft).not.toHaveBeenCalled()
        }
    )

    it.each([
        { case: 'untouched', edit: null, fallback: null, subject: 'Written by the model', status: 'applied' },
        {
            case: 'edited while it loads',
            edit: 'Typed by the person',
            fallback: null,
            subject: 'Typed by the person',
            status: null,
        },
        { case: 'rate limited', edit: null, fallback: 'rate_limited', subject: null, status: 'failed' },
    ])(
        'replaces the link email with the AI draft only when it is $case',
        async ({ edit, fallback, subject, status }) => {
            let respond: (value: unknown) => void = () => {}
            useMocks({
                post: {
                    '/api/projects/:team_id/workflow_email_drafts/': () =>
                        new Promise((resolve) => {
                            respond = resolve
                        }).then((body) => [200, body]),
                },
            })
            logic.unmount()
            router.actions.push(
                urlForNewBroadcastWithAudience({
                    properties: LOCAL_AUDIENCE,
                    source: 'error_tracking',
                    name: 'We fixed it',
                    email: draftMessage({ kind: 'issue_fixed' }),
                    draftSource: { source: 'error_tracking', source_id: 'issue-1' },
                })
            )
            logic = broadcastWizardLogic({ id: 'new' })
            logic.mount()

            await expectLogic(logic).toDispatchActions(['loadAiEmailDraft'])
            expect(logic.values.aiEmailDraftLoading).toBe(true)
            if (edit) {
                logic.actions.setEmail({ ...logic.values.email, subject: edit })
            }
            respond({
                subject: 'Written by the model',
                preheader: '',
                html: '<p>Hi there,</p>\n<p>Second paragraph.</p>',
                text: 'Hi there,\n\nSecond paragraph.',
                generated_by: fallback ? 'template' : 'ai',
                template_reason: fallback,
            })
            await expectLogic(logic).toDispatchActions(['loadAiEmailDraftSuccess'])

            const applied = status === 'applied'
            const template = draftMessage({ kind: 'issue_fixed' })
            expect(logic.values.aiEmailDraftStatus?.status ?? null).toEqual(status)
            expect(logic.values.email.subject).toEqual(subject ?? template.subject)
            expect(logic.values.email.text).toEqual(
                applied ? 'Hi there,\n\nSecond paragraph.' : template.paragraphs.join('\n\n')
            )
            // The name was the link's, so it follows the AI subject and stays put otherwise.
            expect(logic.values.name).toEqual(applied ? 'Written by the model' : 'We fixed it')
        }
    )

    it.each([
        { case: 'lands after the template was branded', withLinkEmail: true },
        { case: 'comes from a link without a template email', withLinkEmail: false },
    ])('keeps the project brand on an AI draft that $case', async ({ withLinkEmail }) => {
        const cell = (inner: string): string =>
            `<table role="presentation"><tbody><tr><td style="padding:10px;"><div>${inner}</div></td></tr></tbody></table>`
        const brandEmail = {
            design: {
                counters: { u_content_text: 1 },
                body: {
                    values: {},
                    rows: [
                        {
                            columns: [
                                {
                                    contents: [
                                        { type: 'image', values: { src: { url: 'https://example.com/logo.png' } } },
                                        { type: 'text', values: { text: '<p>Template body copy</p>' } },
                                        { type: 'custom', values: { unsubscribe: true } },
                                    ],
                                },
                            ],
                        },
                    ],
                },
            },
            html: `<html><body><div class="u-row-container"><div class="u-row"><div class="u-col u-col-100"><div><div>${[
                cell('<img src="https://example.com/logo.png" />'),
                cell('<p>Template body copy</p>'),
                cell('<a href="{{ unsubscribe_url }}">Unsubscribe</a>'),
            ].join('')}</div></div></div></div></div></body></html>`,
        }
        let respond: (value: unknown) => void = () => {}
        let markRequested: () => void = () => {}
        const requested = new Promise<void>((resolve) => {
            markRequested = resolve
        })
        useMocks({
            get: {
                '/api/projects/:team_id/messaging_templates/': () => [
                    200,
                    { count: 1, results: [{ content: { email: brandEmail } }] },
                ],
            },
            post: {
                '/api/projects/:team_id/workflow_email_drafts/': () =>
                    new Promise((resolve) => {
                        respond = resolve
                        markRequested()
                    }).then((body) => [200, body]),
            },
        })
        logic.unmount()
        router.actions.push(
            urlForNewBroadcastWithAudience({
                properties: LOCAL_AUDIENCE,
                source: 'error_tracking',
                ...(withLinkEmail ? { email: draftMessage({ kind: 'issue_fixed' }) } : {}),
                draftSource: { source: 'error_tracking', source_id: 'issue-1' },
            })
        )
        logic = broadcastWizardLogic({ id: 'new' })
        logic.mount()

        await expectLogic(logic).toDispatchActions([withLinkEmail ? 'brandApplied' : 'loadAiEmailDraft'])
        await requested
        respond({
            subject: 'Written by the model',
            preheader: '',
            html: '<p>Model paragraph.</p>',
            text: 'Model paragraph.',
            generated_by: 'ai',
            template_reason: null,
        })
        await expectLogic(logic).toDispatchActions(
            withLinkEmail
                ? ['loadAiEmailDraftSuccess']
                : ['loadAiEmailDraftSuccess', 'loadEmailBrandSuccess', 'brandApplied']
        )

        expect(logic.values.email.subject).toEqual('Written by the model')
        expect(logic.values.email.html).toContain('Model paragraph.')
        expect(logic.values.email.html).toContain('https://example.com/logo.png')
    })

    it('blocks the recipients step until the person chooses, when a link has an audience it cannot use', async () => {
        logic.unmount()
        router.actions.push(
            `/broadcasts/new?audience=${encodeURIComponent('[{"key":"email","type":"person","operator":"exact"}]')}&name=Fix%20shipped`
        )
        logic = broadcastWizardLogic({ id: 'new' })
        logic.mount()

        await expectLogic(logic).toDispatchActions(['rejectLinkAudience']).toNotHaveDispatchedActions(['ensureDraft'])
        expect(logic.values.name).toEqual('Fix shipped')
        expect(logic.values.stepValidationErrors.recipients).toEqual(['Choose who gets this email'])

        logic.actions.setAudienceProperties([
            { key: 'email', type: PropertyFilterType.Person, operator: PropertyOperator.IsSet },
        ])
        expect(logic.values.stepValidationErrors.recipients).toEqual([])
        logic.actions.setAudienceProperties([])
        expect(logic.values.stepValidationErrors.recipients).toEqual(['Choose who gets this email'])

        logic.actions.sendToEveryoneAfterRejectedLink()
        expect(logic.values.stepValidationErrors.recipients).toEqual([])
    })

    test.each([
        { edited: 'only the email', latestName: 'Spring sale', expectedName: 'Spring sale, final' },
        { edited: 'the name too', latestName: 'Spring promo', expectedName: 'Spring promo' },
    ])(
        'an edit saved elsewhere that changed $edited keeps the unsaved local fields it did not change',
        async ({ latestName, expectedName }) => {
            const base = savedBroadcast({ name: 'Spring sale', subject: '', updatedAt: '2026-09-24T10:00:00Z' })
            latest = savedBroadcast({
                name: latestName,
                subject: 'Our spring sale starts today',
                updatedAt: '2026-09-24T10:00:05Z',
            })
            logic.actions.draftAutosaved(base)
            logic.actions.setName('Spring sale, final')
            logic.actions.setAudienceProperties(LOCAL_AUDIENCE)

            await expectLogic(logic, () => {
                logic.actions.resourceEdited({
                    notification_type: 'resource_edited',
                    team_id: 1,
                    resource_type: 'HogFlow',
                    resource_id: base.id,
                    updated_at: latest.updated_at,
                    actor_user_id: null,
                })
            })
                .toDispatchActions(['applyExternalEdit'])
                .toMatchValues({
                    broadcast: latest,
                    name: expectedName,
                    audienceProperties: LOCAL_AUDIENCE,
                    email: expect.objectContaining({ subject: 'Our spring sale starts today' }),
                })
        }
    )

    it.each([
        { case: 'a renamed draft', status: 'draft', name: 'Spring sale, final', saved: ['Spring sale, final'] },
        { case: 'an unchanged name', status: 'draft', name: 'Spring sale', saved: [] },
        { case: 'a blank name', status: 'draft', name: '  ', saved: [] },
        { case: 'a live broadcast', status: 'active', name: 'Spring sale, final', saved: [] },
    ])('saves the name on blur only for $case', async ({ status, name, saved }) => {
        logic.actions.draftAutosaved({
            ...savedBroadcast({ name: 'Spring sale', subject: '', updatedAt: '2026-09-24T10:00:00Z' }),
            status: status as HogFlowApi['status'],
        })
        logic.actions.setName(name)

        await expectLogic(logic, () => {
            logic.actions.saveName()
        }).toFinishAllListeners()

        expect(patchedNames).toEqual(saved)
        if (saved.length) {
            expect(logic.values.broadcast?.name).toEqual(name)
        }
    })

    it.each([
        { case: 'untouched settings', edit: false, enabled: true, params: { utm_source: 'newsletter' } },
        { case: 'settings the user changed', edit: true, enabled: false, params: {} },
    ])('seeds team UTM defaults when the team loads after mount, for $case', ({ edit, enabled, params }) => {
        logic.unmount()
        teamLogic.actions.loadCurrentTeamSuccess(null)
        logic = broadcastWizardLogic({ id: 'new' })
        logic.mount()
        if (edit) {
            logic.actions.setEmailSettings({ trackingEnabled: false })
        }

        teamLogic.actions.loadCurrentTeamSuccess({
            ...MOCK_DEFAULT_TEAM,
            workflows_config: {
                capture_workflows_engagement_events: false,
                email_utm_tags_enabled: true,
                email_utm_params: { utm_source: 'newsletter' },
            },
        })

        expect(logic.values.emailSettings).toMatchObject({ utmTagsEnabled: enabled, utmParams: params })
    })

    it.each([
        { type: 'function_email' as const, stored: {}, connected: true, sensitive: false },
        {
            type: 'function_email' as const,
            stored: { run_link_tag_enabled: false },
            connected: false,
            sensitive: false,
        },
        { type: 'function_email' as const, stored: { sensitive: true }, connected: true, sensitive: true },
        { type: 'function_push' as const, stored: { sensitive: true }, connected: true, sensitive: false },
    ])(
        'reads $stored from a saved $type step as connecting clicks to sessions: $connected',
        async ({ type, stored, connected, sensitive }) => {
            latest = savedBroadcast({ name: 'Spring sale', subject: 'Hi', updatedAt: '2026-09-24T10:00:00Z' })
            const emailStep = latest.actions[1]
            latest.actions[1] = { ...emailStep, type, config: { ...emailStep.config, ...stored } }
            router.actions.push('/broadcasts/broadcast-1')
            const draftLogic = broadcastWizardLogic({ id: 'broadcast-1' })
            draftLogic.mount()
            await expectLogic(draftLogic).toFinishAllListeners()

            expect(draftLogic.values.emailSettings).toMatchObject({ runLinkTagEnabled: connected })
            expect(draftLogic.values.emailStepSensitive).toBe(sensitive)
            draftLogic.unmount()
        }
    )

    it('moves a new broadcast onto its draft URL once the draft is created', async () => {
        router.actions.push('/broadcasts/new')
        await expectLogic(logic, () => {
            logic.actions.setStep('content')
            releaseCreate()
        }).toDispatchActions(['draftAutosaved', 'showSavedDraftUrl'])

        expect(router.values.location.pathname).toContain('/broadcasts/broadcast-1')
        expect(router.values.searchParams).toEqual({ step: 'content' })
    })

    it('opens the email editor on the content step when the review preview asks to modify content', async () => {
        latest = savedBroadcast({ name: 'Spring sale', subject: '', updatedAt: '2026-09-24T10:00:00Z' })
        router.actions.push('/broadcasts/broadcast-1', { utm_source: 'test' })
        const draftLogic = broadcastWizardLogic({ id: 'broadcast-1' })
        draftLogic.mount()
        await expectLogic(draftLogic).toFinishAllListeners()
        draftLogic.actions.setStep('review')

        draftLogic.actions.editEmailContent()

        expect(draftLogic.values.currentStep).toBe('content')
        expect(router.values.searchParams).toEqual({ utm_source: 'test', editor: 'email' })
        draftLogic.unmount()
    })

    it('opens the email editor on the draft URL when an unsaved broadcast asks to modify content from review', async () => {
        router.actions.push('/broadcasts/new')
        logic.actions.setStep('review')

        logic.actions.editEmailContent()
        releaseCreate()
        await expectLogic(logic).toFinishAllListeners()

        expect(router.values.location.pathname).toContain('/broadcasts/broadcast-1')
        expect(router.values.searchParams).toEqual({ step: 'content', editor: 'email' })
    })

    it('closes the email editor on back after an unsaved broadcast opened it from review', async () => {
        router.actions.push('/broadcasts/new')
        const browserHistory = [router.values.location.pathname]
        const { history } = getRouterContext()
        if (!history) {
            throw new Error('The router has no history in this test')
        }
        history.pushState = (_state: unknown, _title: string, url: string): void => {
            browserHistory.push(url)
        }
        history.replaceState = (_state: unknown, _title: string, url: string): void => {
            browserHistory[browserHistory.length - 1] = url
        }
        logic.actions.setStep('review')
        logic.actions.editEmailContent()
        releaseCreate()
        await expectLogic(logic).toFinishAllListeners()
        const editor = emailTemplaterLogic({
            value: { design: null, html: '<p>Hi</p>', subject: 'Spring sale', text: 'Hi', from: '', to: '' },
            onChange: jest.fn(),
            type: 'native_email',
        })
        editor.mount()
        expect(editor.values.isModalOpen).toBe(true)

        browserHistory.pop()
        const { pathname, search } = new URL(browserHistory[browserHistory.length - 1], 'https://example.com')
        router.actions.locationChanged({
            method: 'POP',
            pathname,
            search,
            searchParams: decodeParams(search, '?'),
            hash: '',
            hashParams: {},
            url: pathname + search,
        })
        await expectLogic(editor).toFinishAllListeners()

        expect(editor.values.isModalOpen).toBe(false)
        expect(router.values.location.pathname).toContain('/broadcasts/broadcast-1')
        editor.unmount()
    })

    it('saves the draft and its send time before modify content retries after a failed schedule save', async () => {
        const createdSchedules: Record<string, any>[] = []
        const savedDrafts: string[] = []
        let failSchedules = 1
        useMocks({
            patch: {
                '/api/projects/:team_id/hog_flows/:id/': async ({ request }) => {
                    savedDrafts.push(JSON.stringify(await request.json()))
                    return [200, savedBroadcast({ name: '', subject: '', updatedAt: '2026-09-24T10:00:05Z' })]
                },
            },
            post: {
                '/api/projects/:team_id/hog_flows/:id/schedules/': async ({ request }) => {
                    if (failSchedules > 0) {
                        failSchedules -= 1
                        return [500, { detail: 'Simulated outage' }]
                    }
                    const body = (await request.json()) as Record<string, any>
                    createdSchedules.push(body)
                    return [201, { id: 'schedule-1', ...body }]
                },
            },
        })
        const sendAt = dayjs().add(1, 'day').startOf('minute').toISOString()
        router.actions.push('/broadcasts/new')
        logic.actions.setScheduleMode('later')
        logic.actions.setSendAt(sendAt)
        logic.actions.setStep('review')
        logic.actions.editEmailContent()
        releaseCreate()
        await expectLogic(logic).toFinishAllListeners()
        expect(router.values.location.pathname).toContain('/broadcasts/new')
        expect(logic.values.savingForEmailEditor).toBe(false)
        logic.actions.setAudienceProperties(LOCAL_AUDIENCE)

        logic.actions.editEmailContent()
        logic.actions.editEmailContent()
        await expectLogic(logic).toFinishAllListeners()

        expect(savedDrafts).toEqual([expect.stringContaining('"plan"')])
        expect(createdSchedules).toEqual([expect.objectContaining({ starts_at: sendAt })])
        expect(router.values.location.pathname).toContain('/broadcasts/broadcast-1')
        expect(router.values.searchParams).toEqual({ step: 'content', editor: 'email' })
    })

    it('keeps the step a person picks while the draft that modify content asked for still saves', async () => {
        router.actions.push('/broadcasts/new')
        logic.actions.setStep('review')
        logic.actions.editEmailContent()

        logic.actions.setStep('schedule')
        releaseCreate()
        await expectLogic(logic).toFinishAllListeners()

        expect(router.values.location.pathname).toContain('/broadcasts/broadcast-1')
        expect(router.values.searchParams).toEqual({ step: 'schedule' })
    })

    it.each([
        {
            edit: 'an email edit',
            apply: (): void =>
                logic.actions.setEmail({ ...DEFAULT_BROADCAST_EMAIL, subject: 'Typed during the create' }),
            subject: 'Typed during the create',
            tracking: true,
        },
        {
            edit: 'turning tracking off',
            apply: (): void => logic.actions.setEmailSettings({ trackingEnabled: false }),
            subject: '',
            tracking: false,
        },
    ])('saves $edit made while the draft is created before leaving /broadcasts/new', async (testCase) => {
        router.actions.push('/broadcasts/new')
        logic.actions.setStep('content')
        testCase.apply()
        releaseCreate()

        await expectLogic(logic).toDispatchActions(['draftAutosaved', 'draftAutosaved'])
        await expectLogic(logic).toDispatchActions(['showSavedDraftUrl']).toFinishAllListeners()

        expect(patchedSubjects).toEqual([testCase.subject])
        expect(patchedTracking).toEqual([testCase.tracking])
        expect(router.values.location.pathname).toContain('/broadcasts/broadcast-1')
    })

    it('autosaves a subject edited in place on the review step', async () => {
        router.actions.push('/broadcasts/new')
        logic.actions.setStep('content')
        releaseCreate()
        await expectLogic(logic).toDispatchActions(['draftAutosaved']).toFinishAllListeners()

        logic.actions.setStep('review')
        logic.actions.setEmail({ ...logic.values.email, subject: 'Edited on the review step' })
        await expectLogic(logic).toDispatchActions(['draftAutosaved']).toFinishAllListeners()

        expect(patchedSubjects.at(-1)).toBe('Edited on the review step')
    })

    it('retries a failed email autosave and moves to the draft URL once it saves', async () => {
        router.actions.push('/broadcasts/new')
        logic.actions.setStep('content')
        releaseCreate()
        await expectLogic(logic).toDispatchActions(['draftAutosaved', 'showSavedDraftUrl'])
        router.actions.push('/broadcasts/new')
        failPatches = 1

        logic.actions.setEmail({ ...DEFAULT_BROADCAST_EMAIL, subject: 'Saved on the retry' })

        await expectLogic(logic)
            .toDispatchActions(['setEmail', 'draftAutosaved', 'showSavedDraftUrl'])
            .toFinishAllListeners()
        expect(patchedSubjects).toEqual(['Saved on the retry'])
        expect(router.values.location.pathname).toContain('/broadcasts/broadcast-1')
    })

    it('moves to the draft URL when Continue saves an email edit still waiting on its autosave', async () => {
        router.actions.push('/broadcasts/new')
        logic.actions.setStep('content')
        releaseCreate()
        await expectLogic(logic).toDispatchActions(['draftAutosaved', 'showSavedDraftUrl'])
        router.actions.push('/broadcasts/new')

        logic.actions.setEmail({
            ...DEFAULT_BROADCAST_EMAIL,
            from: { ...DEFAULT_BROADCAST_EMAIL.from, integrationId: 1 },
            subject: 'Typed before Continue',
            html: '<p>Hi</p>',
        })
        await expectLogic(logic, () => {
            logic.actions.continueStep()
        }).toDispatchActions(['nextStep', 'showSavedDraftUrl'])

        expect(patchedSubjects).toEqual(['Typed before Continue'])
        expect(router.values.location.pathname).toContain('/broadcasts/broadcast-1')
    })

    it('saves an email edit still waiting on its autosave before opening the workflow editor', async () => {
        router.actions.push('/broadcasts/new')
        logic.actions.setStep('content')
        releaseCreate()
        await expectLogic(logic).toDispatchActions(['draftAutosaved', 'showSavedDraftUrl'])

        logic.actions.setEmail({ ...DEFAULT_BROADCAST_EMAIL, subject: 'Typed before the handoff' })
        const capture = jest.spyOn(posthog, 'capture')
        await expectLogic(logic, () => {
            logic.actions.openInWorkflowEditorConfirmed()
        })
            .toDispatchActions(['saveBroadcastFinished'])
            .toFinishAllListeners()

        expect(patchedSubjects.at(-1)).toEqual('Typed before the handoff')
        expect(router.values.location.pathname).toContain('/workflows/broadcast-1/workflow')
        expect(capture).toHaveBeenCalledWith('broadcast opened in workflow editor', {
            broadcast_id: 'broadcast-1',
            step: 'content',
        })
    })

    it('saves an email edit made while the workflow editor handoff is saving before it opens the editor', async () => {
        router.actions.push('/broadcasts/new')
        logic.actions.setStep('content')
        releaseCreate()
        await expectLogic(logic).toDispatchActions(['draftAutosaved', 'showSavedDraftUrl'])
        logic.actions.setEmail({ ...DEFAULT_BROADCAST_EMAIL, subject: 'Saved by the handoff' })

        let releasePatch: () => void = () => {}
        holdPatch = new Promise((resolve) => {
            releasePatch = resolve
        })
        const patchStarted = new Promise<void>((resolve) => {
            onPatchStarted = resolve
        })
        logic.actions.openInWorkflowEditorConfirmed()
        await patchStarted
        holdPatch = null
        logic.actions.setEmail({ ...DEFAULT_BROADCAST_EMAIL, subject: 'Typed during the handoff' })
        releasePatch()

        await expectLogic(logic).toDispatchActions(['saveBroadcastFinished']).toFinishAllListeners()
        expect(patchedSubjects.at(-1)).toEqual('Typed during the handoff')
        expect(router.values.location.pathname).toContain('/workflows/broadcast-1/workflow')
    })

    it.each([
        {
            firstSave: 'the workflow editor opens',
            step: 'review' as const,
            save: (): void => logic.actions.openInWorkflowEditorConfirmed(),
            path: '/workflows/broadcast-1/workflow',
        },
        {
            firstSave: 'Continue saves the schedule step',
            step: 'schedule' as const,
            save: (): void => logic.actions.continueStep(),
            path: '/broadcasts/broadcast-1',
        },
    ])('creates the draft and stores its send time when $firstSave before any other save', async (testCase) => {
        const createdSchedules: Record<string, any>[] = []
        useMocks({
            post: {
                '/api/projects/:team_id/hog_flows/:id/schedules/': async ({ request }) => {
                    const body = (await request.json()) as Record<string, any>
                    createdSchedules.push(body)
                    return [201, { id: 'schedule-1', ...body }]
                },
            },
        })
        const sendAt = dayjs().add(1, 'day').startOf('minute').toISOString()
        router.actions.push('/broadcasts/new')
        logic.actions.setScheduleMode('later')
        logic.actions.setSendAt(sendAt)
        logic.actions.setStep(testCase.step)
        releaseCreate()

        await expectLogic(logic, testCase.save).toDispatchActions(['saveBroadcastFinished']).toFinishAllListeners()

        expect(createdSchedules).toEqual([expect.objectContaining({ starts_at: sendAt, rrule: expect.any(String) })])
        expect(router.values.location.pathname).toContain(testCase.path)
    })

    it.each([
        { outcome: 'saves it', editedElsewhere: false, otherTabSchedules: [], saved: 1, deleted: [] },
        {
            outcome: 'replaces a schedule another tab saved',
            editedElsewhere: false,
            otherTabSchedules: [{ id: 'saved-in-another-tab' }],
            saved: 1,
            deleted: ['saved-in-another-tab'],
        },
        {
            outcome: 'leaves it for Continue when another tab changed the broadcast',
            editedElsewhere: true,
            otherTabSchedules: [],
            saved: 0,
            deleted: [],
        },
        {
            outcome: 'takes it back when another tab launched during the write',
            editedElsewhere: false,
            otherTabSchedules: [{ id: 'removed-by-launch' }],
            launchedDuringWrite: true,
            saved: 0,
            deleted: ['removed-by-launch', 'schedule-1'],
        },
    ])(
        'on a send time picked on the schedule step, $outcome',
        async ({ editedElsewhere, otherTabSchedules, launchedDuringWrite, saved, deleted }) => {
            const createdSchedules: Record<string, any>[] = []
            const deletedSchedules: string[] = []
            useMocks({
                post: {
                    '/api/projects/:team_id/hog_flows/:id/schedules/': async ({ request }) => {
                        const body = (await request.json()) as Record<string, any>
                        createdSchedules.push(body)
                        if (launchedDuringWrite) {
                            latest = { ...latest, status: 'active' }
                        }
                        return [201, { id: 'schedule-1', ...body }]
                    },
                },
                delete: {
                    '/api/projects/:team_id/hog_flows/:id/schedules/:schedule_id/': ({ params }) => {
                        deletedSchedules.push(String(params.schedule_id))
                        return [params.schedule_id === 'removed-by-launch' ? 404 : 204]
                    },
                },
            })
            router.actions.push('/broadcasts/new')
            logic.actions.setStep('content')
            releaseCreate()
            await expectLogic(logic).toDispatchActions(['draftAutosaved'])
            latest = {
                ...logic.values.broadcast!,
                updated_at: editedElsewhere ? '2026-09-24T11:00:00Z' : logic.values.broadcast!.updated_at,
                schedules: otherTabSchedules as any,
            }
            logic.actions.setStep('schedule')
            const sendAt = dayjs().add(1, 'day').startOf('minute').toISOString()

            logic.actions.setScheduleMode('later')
            logic.actions.setSendAt(sendAt)
            await expectLogic(logic).toFinishAllListeners()

            expect(createdSchedules).toHaveLength(launchedDuringWrite ? 1 : saved)
            expect(deletedSchedules).toEqual(deleted)
            expect(logic.values.broadcast?.schedules).toHaveLength(saved)
        }
    )

    it('keeps an email edit made while Continue is saving and moves to the draft URL after it saves', async () => {
        const validEmail = {
            ...DEFAULT_BROADCAST_EMAIL,
            from: { ...DEFAULT_BROADCAST_EMAIL.from, integrationId: 1 },
            html: '<p>Hi</p>',
        }
        router.actions.push('/broadcasts/new')
        logic.actions.setStep('content')
        releaseCreate()
        await expectLogic(logic).toDispatchActions(['draftAutosaved'])
        logic.actions.setEmail({ ...validEmail, subject: 'Saved by Continue' })
        await expectLogic(logic).toDispatchActions(['draftAutosaved', 'showSavedDraftUrl'])
        router.actions.push('/broadcasts/new')
        patchedSubjects = []

        let releasePatch: () => void = () => {}
        holdPatch = new Promise((resolve) => {
            releasePatch = resolve
        })
        const patchStarted = new Promise<void>((resolve) => {
            onPatchStarted = resolve
        })
        logic.actions.continueStep()
        await patchStarted
        holdPatch = null
        logic.actions.setEmail({ ...validEmail, subject: 'Typed during Continue' })
        releasePatch()

        await expectLogic(logic).toDispatchActions(['nextStep', 'draftAutosaved', 'showSavedDraftUrl'])
        expect(patchedSubjects).toEqual(['Saved by Continue', 'Typed during Continue'])
        expect(router.values.location.pathname).toContain('/broadcasts/broadcast-1')
    })

    it.each([
        {
            stop: 'the audience is over the batch limit',
            affected: 60000,
            rateLimited: null,
            editedElsewhere: false,
            step: 'recipients',
        },
        {
            stop: 'the audience needs a sending rate limit',
            affected: 60000,
            rateLimited: { max_emails_per_hour: 1000, max_days: 7, limit: 168000 },
            editedElsewhere: false,
            step: 'schedule',
        },
        {
            stop: 'the draft was edited elsewhere',
            affected: 10,
            rateLimited: null,
            editedElsewhere: true,
            step: 'review',
        },
    ])(
        'moves to the draft URL when a launch from /broadcasts/new stops because $stop',
        async ({ affected, rateLimited, editedElsewhere, step }) => {
            latest = savedBroadcast({
                name: '',
                subject: 'Edited by the assistant',
                updatedAt: editedElsewhere ? '2026-09-24T10:00:09Z' : '2026-09-24T10:00:00Z',
            })
            useMocks({
                post: {
                    '/api/projects/:team_id/hog_flows/user_blast_radius/': () => [
                        200,
                        {
                            affected,
                            total: affected,
                            limit: 50000,
                            dedupe_key: 'email',
                            confirm_token: 'token',
                            rate_limited: rateLimited,
                        },
                    ],
                },
            })
            router.actions.push('/broadcasts/new')
            logic.actions.setEmail({
                ...DEFAULT_BROADCAST_EMAIL,
                from: { ...DEFAULT_BROADCAST_EMAIL.from, integrationId: 1 },
                subject: 'Launch over the limit',
                html: '<p>Hi</p>',
            })
            releaseCreate()

            logic.actions.setStep('review')
            await expectLogic(logic, () => {
                logic.actions.launchBroadcast()
            }).toDispatchActions(['saveBroadcastFinished', 'launchBroadcastFinished', 'showSavedDraftUrl'])

            expect(router.values.location.pathname).toContain('/broadcasts/broadcast-1')
            expect(router.values.searchParams).toEqual({ step })
        }
    )

    it.each([
        { where: 'stays on the page', leaves: false, path: '/broadcasts/broadcast-1' },
        { where: 'leaves while it sends', leaves: true, path: '/broadcasts' },
    ])('finishes the launch and keeps the broadcast live when the person $where', async ({ leaves, path }) => {
        latest = savedBroadcast({ name: '', subject: 'Spring sale', updatedAt: '2026-09-24T10:00:00Z' })
        const statusPatches: string[] = []
        let batchJobStarted: () => void = () => {}
        const batchJobRequested = new Promise<void>((resolve) => {
            batchJobStarted = resolve
        })
        let releaseBatchJob: () => void = () => {}
        const batchJobHeld = new Promise<void>((resolve) => {
            releaseBatchJob = resolve
        })
        useMocks({
            get: { '/api/projects/:team_id/hog_flows/:id/batch_jobs/': { results: [] } },
            post: {
                '/api/projects/:team_id/hog_flows/:id/batch_jobs/': async () => {
                    batchJobStarted()
                    await batchJobHeld
                    return [201, { id: 'job-1', status: 'queued' }]
                },
            },
            patch: {
                '/api/projects/:team_id/hog_flows/:id/': async ({ request }) => {
                    const { status } = (await request.json()) as { status?: string }
                    if (status) {
                        statusPatches.push(status)
                    }
                    return [200, { ...latest, status: status ?? latest.status }]
                },
            },
        })
        const capture = jest.spyOn(posthog, 'capture')
        router.actions.push('/broadcasts/new')
        logic.actions.setEmail({
            ...DEFAULT_BROADCAST_EMAIL,
            from: { ...DEFAULT_BROADCAST_EMAIL.from, integrationId: 1 },
            subject: 'Spring sale',
            html: '<p>Hi</p>',
        })
        releaseCreate()
        logic.actions.setStep('review')

        logic.actions.launchBroadcast()
        await batchJobRequested
        if (leaves) {
            logic.unmount()
            router.actions.push('/broadcasts')
        }
        releaseBatchJob()
        await expectLogic(logic).toDispatchActions(['launchBroadcastFinished'])

        expect(statusPatches).toEqual(['active'])
        expect(capture).toHaveBeenCalledWith(
            'broadcast launched',
            expect.objectContaining({ broadcast_id: 'broadcast-1', schedule_mode: 'now' })
        )
        expect(router.values.location.pathname).toMatch(new RegExp(`${path}$`))
        if (leaves) {
            logic.mount()
        }
    })

    it('removes schedules another tab saved before or during the launch', async () => {
        latest = {
            ...savedBroadcast({ name: '', subject: 'Spring sale', updatedAt: '2026-09-24T10:00:00Z' }),
            schedules: [{ id: 'saved-in-another-tab' } as any],
        }
        const deletedSchedules: string[] = []
        useMocks({
            get: { '/api/projects/:team_id/hog_flows/:id/batch_jobs/': { results: [] } },
            post: { '/api/projects/:team_id/hog_flows/:id/batch_jobs/': [201, { id: 'job-1', status: 'queued' }] },
            patch: {
                '/api/projects/:team_id/hog_flows/:id/': async ({ request }) => {
                    const { status } = (await request.json()) as { status?: string }
                    // Another tab's autosave lands after the launch read the schedules it replaces.
                    latest = {
                        ...latest,
                        schedules: [...(latest.schedules ?? []), { id: 'saved-during-launch' } as any],
                    }
                    return [200, { ...latest, status: status ?? latest.status }]
                },
            },
            delete: {
                '/api/projects/:team_id/hog_flows/:id/schedules/:schedule_id/': ({ params }) => {
                    deletedSchedules.push(String(params.schedule_id))
                    latest = { ...latest, schedules: latest.schedules?.filter((s) => s.id !== params.schedule_id) }
                    return [204]
                },
            },
        })
        router.actions.push('/broadcasts/new')
        logic.actions.setEmail({
            ...DEFAULT_BROADCAST_EMAIL,
            from: { ...DEFAULT_BROADCAST_EMAIL.from, integrationId: 1 },
            subject: 'Spring sale',
            html: '<p>Hi</p>',
        })
        releaseCreate()
        logic.actions.setStep('review')

        await expectLogic(logic, () => logic.actions.launchBroadcast()).toDispatchActions(['launchBroadcastFinished'])

        expect(deletedSchedules).toEqual(['saved-in-another-tab', 'saved-during-launch'])
    })

    it.each([
        {
            outcome: 'restores its schedule when another tab replaced it during the swap',
            otherTabLaunchedFirst: false,
            created: ['launch-1', 'launch-2'],
            deleted: ['saved-during-launch'],
            remaining: ['launch-2'],
        },
        {
            outcome: 'removes its schedule when another tab launched first',
            otherTabLaunchedFirst: true,
            created: ['launch-1'],
            deleted: ['launch-1'],
            remaining: [],
        },
        {
            outcome: 'keeps its schedule when the activation may have gone through',
            activationResponseLost: true,
            created: ['launch-1'],
            deleted: [],
            remaining: ['launch-1'],
        },
    ])(
        'on a scheduled launch, $outcome',
        async ({ otherTabLaunchedFirst, activationResponseLost, created, deleted, remaining }) => {
            latest = savedBroadcast({ name: '', subject: 'Spring sale', updatedAt: '2026-09-24T10:00:00Z' })
            const createdSchedules: string[] = []
            const deletedSchedules: string[] = []
            useMocks({
                post: {
                    '/api/projects/:team_id/hog_flows/:id/schedules/': async ({ request }) => {
                        const id = `launch-${createdSchedules.length + 1}`
                        createdSchedules.push(id)
                        latest = { ...latest, schedules: [...(latest.schedules ?? []), { id } as any] }
                        return [201, { id, ...((await request.json()) as Record<string, any>) }]
                    },
                },
                patch: {
                    '/api/projects/:team_id/hog_flows/:id/': async ({ request }) => {
                        const { status } = (await request.json()) as { status?: string }
                        if (status === 'active' && otherTabLaunchedFirst) {
                            return [409, { detail: 'edited elsewhere' }]
                        }
                        if (status === 'active' && activationResponseLost) {
                            return [504, { detail: 'gateway timeout' }]
                        }
                        if (status === 'active') {
                            // Another tab's autosave swaps the launch's schedule for its own pick.
                            latest = { ...latest, schedules: [{ id: 'saved-during-launch' } as any] }
                        }
                        return [200, { ...latest, status: status ?? latest.status }]
                    },
                },
                delete: {
                    '/api/projects/:team_id/hog_flows/:id/schedules/:schedule_id/': ({ params }) => {
                        deletedSchedules.push(String(params.schedule_id))
                        latest = { ...latest, schedules: latest.schedules?.filter((s) => s.id !== params.schedule_id) }
                        return [204]
                    },
                },
            })
            router.actions.push('/broadcasts/new')
            logic.actions.setEmail({
                ...DEFAULT_BROADCAST_EMAIL,
                from: { ...DEFAULT_BROADCAST_EMAIL.from, integrationId: 1 },
                subject: 'Spring sale',
                html: '<p>Hi</p>',
            })
            releaseCreate()
            logic.actions.setScheduleMode('later')
            logic.actions.setSendAt(dayjs().add(1, 'day').startOf('minute').toISOString())
            logic.actions.setStep('review')

            await expectLogic(logic, () => logic.actions.launchBroadcast()).toDispatchActions([
                'launchBroadcastFinished',
            ])

            expect(createdSchedules).toEqual(created)
            expect(deletedSchedules).toEqual(deleted)
            expect((latest.schedules ?? []).map((s) => s.id)).toEqual(remaining)
        }
    )

    it('refreshes the realtime cohort status until the cohort is ready, past a failed check', async () => {
        const states = ['needs_attention', 'error', 'ready']
        let calls = 0
        useMocks({
            post: {
                '/api/projects/:team_id/hog_flows/user_blast_radius/': async ({ request }) => {
                    // The recipient email check and the channel reach counts post here too. Only the
                    // audience size asks for the email dedupe, so only it reads the next state.
                    const { sends_email } = (await request.json()) as { sends_email?: boolean }
                    if (!sends_email) {
                        return [200, { affected: 0, total: 0 }]
                    }
                    const state = states[Math.min(calls++, states.length - 1)]
                    if (state === 'error') {
                        return [500, { detail: 'Simulated outage' }]
                    }
                    return [
                        200,
                        {
                            affected: 0,
                            total: 0,
                            realtime_cohort: { id: 42, name: 'Upgraded', state, percent_complete: null },
                        },
                    ]
                },
            },
        })
        const statusLoaded =
            (state: string) =>
            (action: { type: string; payload?: { blastRadius?: BlastRadiusApi | null } }): boolean =>
                action.type === logic.actionTypes.loadBlastRadiusSuccess &&
                action.payload?.blastRadius?.realtime_cohort?.state === state
        await expectLogic(logic, () => {
            logic.actions.setAudienceProperties([
                { type: PropertyFilterType.Cohort, key: 'id', value: 42, operator: PropertyOperator.In },
            ])
        }).toDispatchActions([statusLoaded('needs_attention')])

        jest.useFakeTimers()
        try {
            await jest.advanceTimersByTimeAsync(20000)
            await expectLogic(logic).toDispatchActions([statusLoaded('ready')])
            expect(logic.values.blastRadius?.realtime_cohort?.state).toEqual('ready')

            await jest.advanceTimersByTimeAsync(30000)
            expect(calls).toEqual(3)
        } finally {
            jest.useRealTimers()
        }
    })

    it.each([
        {
            answer: 'the rejection of an unfinished filter',
            response: [
                400,
                { type: 'validation_error', code: 'invalid_input', detail: 'An audience filter is incomplete.' },
            ],
            settledBy: 'loadBlastRadiusSuccess',
            blastRadiusError: 'An audience filter is incomplete.',
            toasts: [],
            reportedStatuses: [],
        },
        {
            answer: 'a query over its size limit',
            response: [400, { type: 'validation_error', code: 'too_many_bytes', detail: 'Simulated query size limit' }],
            settledBy: 'loadBlastRadiusFailure',
            blastRadiusError: null,
            toasts: [expect.stringContaining('Simulated query size limit')],
            reportedStatuses: [400],
        },
        {
            answer: 'a server error',
            response: [500, { detail: 'Simulated outage' }],
            settledBy: 'loadBlastRadiusFailure',
            blastRadiusError: null,
            toasts: [expect.stringContaining('Simulated outage')],
            reportedStatuses: [500],
        },
    ])(
        'settles the audience size without a count on $answer',
        async ({ response, settledBy, blastRadiusError, toasts, reportedStatuses }) => {
            const reportedExceptions: { status?: number }[] = []
            const captureException = jest.spyOn(posthog, 'captureException').mockImplementation((error) => {
                reportedExceptions.push(error as { status?: number })
                return undefined as any
            })
            toast.dismiss()
            render(createElement(ToastContainer))
            try {
                await expectLogic(logic).toFinishAllListeners().clearHistory()
                useMocks({ post: { '/api/projects/:team_id/hog_flows/user_blast_radius/': () => response } })
                logic.actions.setAudienceProperties([
                    {
                        type: PropertyFilterType.Person,
                        key: 'plan',
                        operator: PropertyOperator.Exact,
                    } as AnyPropertyFilter,
                ])

                await expectLogic(logic, () => {
                    logic.actions.loadBlastRadius()
                })
                    .toDispatchActions([settledBy])
                    .toMatchValues({ blastRadius: null, blastRadiusError })
                await act(async () => {})
                expect({
                    toasts: Array.from(document.querySelectorAll('.Toastify__toast'), (t) => t.textContent),
                    reportedStatuses: [...new Set(reportedExceptions.map((error) => error.status))],
                }).toEqual({ toasts, reportedStatuses })
            } finally {
                cleanup()
                toast.dismiss()
                captureException.mockRestore()
            }
        }
    )

    it.each([
        { opens: 'a broadcast', origin_product: 'broadcasts', actions: undefined, recent: true },
        {
            opens: 'an unowned workflow shaped like a broadcast',
            origin_product: null,
            actions: undefined,
            recent: true,
        },
        { opens: 'a workflow another product owns', origin_product: 'loops', actions: undefined, recent: false },
        {
            opens: 'an unowned workflow of another shape',
            origin_product: null,
            actions: [{ id: 'trigger_node', name: 'Trigger', type: 'trigger', config: { type: 'event' } }],
            recent: false,
        },
    ])('opening $opens records a recent only when the page shows it', async ({ origin_product, actions, recent }) => {
        const id = '01a1f39d-0000-7000-8000-000000000002'
        const base = savedBroadcast({ name: 'Launch email', subject: 'Hi', updatedAt: '2026-09-24T10:00:00Z' })
        const flow = { ...base, id, origin_product, actions: actions ?? base.actions } as HogFlowApi
        useMocks({ get: { '/api/projects/:team_id/hog_flows/:id/': () => [200, flow] } })
        const opened = broadcastWizardLogic({ id })
        try {
            await expectLogic(opened, () => {
                opened.mount()
            }).toDispatchActions(['loadBroadcastSuccess'])
            expect(opened.values.todayRecent).toEqual(
                recent ? { type: 'broadcast', name: 'Launch email', href: `/broadcasts/${id}` } : null
            )
        } finally {
            opened.unmount()
        }
    })

    it.each([
        {
            answer: 'a broadcast that does not exist',
            response: [404, { detail: 'Not found.' }],
            toasts: [],
            reportedStatuses: [],
        },
        {
            answer: 'a server error',
            response: [500, { detail: 'Simulated outage' }],
            toasts: [expect.stringContaining("Couldn't load the broadcast.")],
            reportedStatuses: [500],
        },
    ])(
        'loading $answer toasts at most once and reports only an unexpected failure',
        async ({ response, toasts, reportedStatuses }) => {
            const reportedExceptions: { status?: number }[] = []
            const captureException = jest.spyOn(posthog, 'captureException').mockImplementation((error) => {
                reportedExceptions.push(error as { status?: number })
                return undefined as any
            })
            useMocks({ get: { '/api/projects/:team_id/hog_flows/:id/': () => response } })
            toast.dismiss()
            render(createElement(ToastContainer))
            const opened = broadcastWizardLogic({ id: '01a1f39d-0000-7000-8000-000000000001' })
            try {
                await expectLogic(opened, () => {
                    opened.mount()
                })
                    .toDispatchActions(['loadBroadcastFailure'])
                    .toMatchValues({ broadcast: null })
                await act(async () => {})
                expect({
                    toasts: Array.from(document.querySelectorAll('.Toastify__toast'), (t) => t.textContent),
                    reportedStatuses: [...new Set(reportedExceptions.map((error) => error.status))],
                }).toEqual({ toasts, reportedStatuses })
            } finally {
                opened.unmount()
                cleanup()
                toast.dismiss()
                captureException.mockRestore()
            }
        }
    )

    it('drops the rejection of an audience size check that a newer check replaced', async () => {
        await expectLogic(logic).toFinishAllListeners().clearHistory()
        let releaseFirst = (): void => {}
        const firstHeld = new Promise<void>((resolve) => {
            releaseFirst = resolve
        })
        let calls = 0
        useMocks({
            post: {
                '/api/projects/:team_id/hog_flows/user_blast_radius/': async () => {
                    if (calls++ === 0) {
                        await firstHeld
                        return [
                            400,
                            {
                                type: 'validation_error',
                                code: 'invalid_input',
                                detail: 'An audience filter is incomplete.',
                            },
                        ]
                    }
                    return [500, { detail: 'Simulated outage' }]
                },
            },
        })

        await expectLogic(logic, () => {
            logic.actions.loadBlastRadius()
            logic.actions.loadBlastRadius()
        }).toDispatchActions(['loadBlastRadiusFailure'])
        releaseFirst()

        await expectLogic(logic).toFinishAllListeners().toMatchValues({ blastRadius: null, blastRadiusError: null })
        toast.dismiss()
    })

    const dynamicCohort = { id: 42, name: 'Upgraded', is_static: false, is_calculating: true }
    it.each([
        [
            'an uploaded list that is still matching',
            { id: 42, name: 'Spring list', is_static: true, is_calculating: true },
            null,
            ['"Spring list" is still matching people. You can launch when it finishes.'],
        ],
        [
            'a cohort before its first calculation',
            dynamicCohort,
            null,
            [`"Upgraded" is still calculating who's in it. You can launch when it finishes.`],
        ],
        [
            'a real-time cohort the send waits for',
            dynamicCohort,
            { id: 42, name: 'Upgraded', state: 'building', percent_complete: null },
            [],
        ],
    ])('checks the audience cohorts at launch: %s', async (_desc, cohort, realtimeCohort, expectedErrors) => {
        useMocks({
            get: { '/api/projects/:team_id/cohorts/:id/': cohort },
            post: {
                '/api/projects/:team_id/hog_flows/user_blast_radius/': () => [
                    200,
                    { affected: 0, total: 0, realtime_cohort: realtimeCohort },
                ],
            },
        })
        logic.actions.setEmail({
            ...DEFAULT_BROADCAST_EMAIL,
            from: { ...DEFAULT_BROADCAST_EMAIL.from, integrationId: 1 },
            subject: 'Spring sale',
            html: '<p>Hi</p>',
        })
        logic.actions.setAudienceProperties([
            { type: PropertyFilterType.Cohort, key: 'id', value: 42, operator: PropertyOperator.In },
        ])
        await expectLogic(logic, () => {
            logic.actions.loadBlastRadius()
        }).toDispatchActions(['loadBlastRadiusSuccess'])
        logic.actions.setStep('review')

        await expectLogic(logic, () => {
            logic.actions.launchBroadcast()
        }).toDispatchActions(['setAudienceCohortLaunchErrors'])

        expect(logic.values.stepValidationErrors.review).toEqual(expectedErrors)
    })

    it.each([
        { sender: 'a sender that still exists', integrationId: 1, integrationIds: undefined, expected: [] },
        { sender: 'a deleted sender', integrationId: 7, integrationIds: undefined, expected: [DELETED_SENDER_ERROR] },
        {
            sender: 'a deleted sender in the rotation',
            integrationId: 1,
            integrationIds: [1, 7],
            expected: [DELETED_SENDER_ERROR],
        },
    ])('flags $sender on the content step and once on review', async ({ integrationId, integrationIds, expected }) => {
        integrationsLogic.mount()
        await expectLogic(integrationsLogic, () => {
            integrationsLogic.actions.loadIntegrations()
        }).toDispatchActions(['loadIntegrationsSuccess'])

        logic.actions.setEmail({
            ...DEFAULT_BROADCAST_EMAIL,
            from: { ...DEFAULT_BROADCAST_EMAIL.from, integrationId, integrationIds },
            subject: 'Spring sale',
            html: '<p>Hi</p>',
        })

        expect(logic.values.stepValidationErrors.content).toEqual(expected)
        expect(logic.values.stepValidationErrors.review).toEqual(expected)
    })

    it.each([
        { field: 'link in the body', email: { html: '<a href="https://example.com/?n={{%20person.name%20}">Hi</a>' } },
        { field: 'subject', email: { subject: 'Hi {{ person.name }' } },
    ])('blocks the content step on Liquid that cannot parse in the $field', ({ email }) => {
        // The email editor saves a link's spaces as %20, inside the tag too.
        const valid = {
            ...DEFAULT_BROADCAST_EMAIL,
            from: { integrationId: 1 },
            subject: 'Spring sale',
            html: '<a href="https://example.com/?n={{%20person.properties.name%20|%20url_encode%20}}">Hi</a>',
        }
        logic.actions.setEmail({ ...valid, ...email })
        expect(logic.values.stepValidationErrors.content).toEqual([expect.stringMatching(/^Liquid template error: /)])

        logic.actions.setEmail(valid)
        expect(logic.values.stepValidationErrors.content).toEqual([])
    })

    it('puts a preheader error on the preheader, and parses a tag that spans lines', () => {
        const email = {
            ...DEFAULT_BROADCAST_EMAIL,
            subject: 'Spring sale',
            preheader: 'Hi {{ person.name }',
            html: '<p>{{\n person.properties.name | default: &quot;friend&quot;\n}}</p>',
        }

        expect(getBroadcastTemplatingErrors('email', email, DEFAULT_BROADCAST_PUSH, null)).toEqual({
            subject: undefined,
            preheader: expect.stringMatching(/^Liquid template error: /),
            body: undefined,
            to: undefined,
        })
    })

    it.each([
        { case: 'an audience under the limit', affected: 3000, rateLimit: null, expected: null },
        {
            case: 'an audience a sending rate limit can reach',
            affected: 10000,
            rateLimit: null,
            expected: { affected: 10000, minPerHour: 60, maxPerHour: 62, days: 7 },
        },
        {
            case: 'an audience a rate limit that is too fast cannot reach',
            affected: 10000,
            rateLimit: { count: 100, period: 'hour' as const },
            expected: { affected: 10000, minPerHour: 60, maxPerHour: 62, days: 7 },
        },
        {
            case: 'an audience the chosen rate limit reaches',
            affected: 10000,
            rateLimit: { count: 1, period: 'minute' as const },
            expected: null,
        },
        { case: 'an audience too large for any sending rate', affected: 10417, rateLimit: null, expected: null },
    ])('asks for a sending rate limit for $case', ({ affected, rateLimit, expected }) => {
        // The slowest rate has to reach everyone in max_days, or the server keeps the normal limit.
        const blastRadius: BlastRadiusApi = {
            affected,
            total: affected,
            limit: 3000,
            dedupe_key: 'email',
            confirm_token: 'token',
            rate_limited: { max_emails_per_hour: 62, max_days: 7, limit: 62 * 24 * 7 },
        }
        expect(rateLimitNeededForAudience(blastRadius, rateLimit)).toEqual(expected)
    })

    it('asks for a rate limit on the schedule step only once one is set, and applies the suggested rate', () => {
        logic.actions.loadBlastRadiusSuccess({
            affected: 10000,
            total: 10000,
            limit: 3000,
            dedupe_key: 'email',
            confirm_token: 'token',
            rate_limited: { max_emails_per_hour: 62, max_days: 7, limit: 62 * 24 * 7 },
        })
        expect(logic.values.stepValidationErrors.schedule).toEqual([])
        expect(logic.values.stepValidationErrors.review).toContain(logic.values.rateLimitMessage)

        logic.actions.setEmailRateLimit({ count: 100, period: 'hour' })
        expect(logic.values.stepValidationErrors.schedule).toEqual([logic.values.rateLimitMessage])

        logic.actions.applySuggestedRateLimit()
        expect(logic.values.emailRateLimit).toEqual({ count: 62, period: 'hour' })
        expect(logic.values.stepValidationErrors.schedule).toEqual([])
        expect(logic.values.rateLimitNeeded).toBeNull()
        expect(logic.values.audienceLimit).toEqual(62 * 24 * 7)
    })

    it('leaves push text saved as Hog unparsed', () => {
        const broadcast = {
            actions: [
                {
                    type: 'function_push',
                    config: { inputs: { title: { value: '', templating: 'hog' }, body: { value: '' } } },
                },
            ],
        } as unknown as HogFlowApi
        const push = { ...DEFAULT_BROADCAST_PUSH, title: 'Hi {person.name}', body: 'Sale {{ ends' }

        expect(getBroadcastTemplatingErrors('push', DEFAULT_BROADCAST_EMAIL, push, broadcast)).toEqual({
            title: undefined,
            message: undefined,
        })
        expect(getBroadcastTemplatingErrors('push', DEFAULT_BROADCAST_EMAIL, push, null).message).toMatch(
            /^Liquid template error: /
        )
    })

    it('counts the audience missing the To field property on the review step only, and never for an unfiltered audience', async () => {
        const missingByProperty: Record<string, number> = { email: 98, $email: 0 }
        const checkedFilters: { key: string; operator?: string }[][] = []
        useMocks({
            post: {
                '/api/projects/:team_id/hog_flows/user_blast_radius/': async ({ request }) => {
                    const { filters } = (await request.json()) as {
                        filters: { properties: { key: string; operator?: string }[] }
                    }
                    const last = filters.properties[filters.properties.length - 1]
                    if (!last || last.operator !== PropertyOperator.IsNotSet) {
                        return [200, { affected: 98, total: 1000 }]
                    }
                    checkedFilters.push(filters.properties)
                    return [200, { affected: missingByProperty[last.key], total: 1000 }]
                },
            },
        })
        logic.actions.setAudienceProperties(LOCAL_AUDIENCE)
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ recipientsWithoutEmail: null })
        expect(checkedFilters).toEqual([])

        logic.actions.setStep('review')
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ recipientsWithoutEmail: 98 })
        expect(checkedFilters.at(-1)).toEqual([
            ...LOCAL_AUDIENCE,
            { key: 'email', type: PropertyFilterType.Person, operator: PropertyOperator.IsNotSet },
        ])

        logic.actions.setEmail({ ...DEFAULT_BROADCAST_EMAIL, to: { email: '{{ person.properties.$email }}' } })
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ recipientsWithoutEmail: 0 })

        logic.actions.setEmail({ ...DEFAULT_BROADCAST_EMAIL, to: { email: 'team@example.com' } })
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ recipientsWithoutEmail: null })

        const requestsBefore = checkedFilters.length
        logic.actions.setEmail(DEFAULT_BROADCAST_EMAIL)
        logic.actions.setAudienceProperties([])
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ recipientsWithoutEmail: null })
        expect(checkedFilters).toHaveLength(requestsBefore)
    })

    it('starts a new broadcast with the only verified sender without creating a draft', async () => {
        const createDraft = jest.fn()
        useMocks({ post: { '/api/projects/:team_id/hog_flows/': () => createDraft() } })
        integrationsLogic.mount()

        await expectLogic(logic, () => {
            integrationsLogic.actions.loadIntegrations()
        }).toDispatchActions(['defaultSenderApplied'])

        expect(logic.values.email.from).toEqual({ integrationId: 1 })
        expect(logic.values.stepValidationErrors.content).not.toContain('Choose an email sender')
        expect(createDraft).not.toHaveBeenCalled()
    })

    it('saves the next draft edit with the sender that can send when the project default stopped', async () => {
        logic.unmount()
        let createdDrafts = 0
        useMocks({
            post: {
                '/api/projects/:team_id/hog_flows/': () => {
                    createdDrafts += 1
                    return [201, savedBroadcast({ name: '', subject: '', updatedAt: '2026-09-24T10:00:00Z' })]
                },
            },
            get: {
                '/api/projects/:team_id/integrations/': {
                    results: [
                        { id: 1, kind: 'email', config: { verified: true, ses_sending_status: 'failed' } },
                        { id: 2, kind: 'email', config: { verified: true } },
                    ],
                    count: 2,
                },
            },
        })
        initKeaTests()
        teamLogic.actions.loadCurrentTeamSuccess({
            ...MOCK_DEFAULT_TEAM,
            workflows_config: { default_email_integration_id: 1 },
        } as any)
        logic = broadcastWizardLogic({ id: 'new' })
        logic.mount()
        router.actions.push('/broadcasts/new')
        logic.actions.setStep('content')
        await waitFor(() => expect(createdDrafts).toBe(1))
        await expectLogic(logic).toFinishAllListeners()

        jest.useFakeTimers()
        try {
            logic.actions.setEmail({ ...logic.values.email, subject: 'Spring sale' })
            await jest.advanceTimersByTimeAsync(1000)
            await waitFor(() => expect(patchedSenders).toEqual([{ integrationId: 2 }]))
        } finally {
            jest.useRealTimers()
        }
    })

    it('resumes a saved draft on the step in its URL and drops the step from the URL', async () => {
        latest = savedBroadcast({ name: 'Spring sale', subject: '', updatedAt: '2026-09-24T10:00:00Z' })
        router.actions.push('/broadcasts/broadcast-1', { step: 'content', other: 'kept' })
        const draftLogic = broadcastWizardLogic({ id: 'broadcast-1' })

        await expectLogic(draftLogic, () => {
            draftLogic.mount()
        })
            .toDispatchActions(['hydrateFromBroadcast', 'setStep'])
            .toMatchValues({ currentStep: 'content' })
        expect(router.values.searchParams).toEqual({ other: 'kept' })
        draftLogic.unmount()
    })

    it.each([true, undefined])(
        'previews a saved broadcast with the test account setting it sends with: %s',
        async (filterTestAccounts) => {
            const filters = { properties: LOCAL_AUDIENCE, filter_test_accounts: filterTestAccounts }
            const saved = savedBroadcast({ name: 'Spring sale', subject: 'Hi', updatedAt: '2026-09-24T10:00:00Z' })
            latest = {
                ...saved,
                actions: saved.actions.map((action) =>
                    action.type === 'trigger' ? { ...action, config: { type: 'batch', filters } } : action
                ),
            } as HogFlowApi
            const previewed: Record<string, unknown>[] = []
            useMocks({
                post: {
                    '/api/projects/:team_id/hog_flows/user_blast_radius/': async ({ request }) => {
                        previewed.push(((await request.json()) as { filters: Record<string, unknown> }).filters)
                        return [200, { affected: 9, total: 1000 }]
                    },
                },
            })
            const draftLogic = broadcastWizardLogic({ id: 'broadcast-1' })
            await expectLogic(draftLogic, () => {
                draftLogic.mount()
            }).toDispatchActions(['hydrateFromBroadcast'])

            draftLogic.actions.setStep('recipients')
            await expectLogic(draftLogic).toFinishAllListeners()

            expect(previewed.length).toBeGreaterThan(0)
            expect(previewed.every((sent) => sent.filter_test_accounts === filterTestAccounts)).toBe(true)
            draftLogic.unmount()
        }
    )

    it.each([
        { remaining: 6000, limit: { count: 100, period: 'minute' }, expected: '1h' },
        { remaining: 500, limit: { count: 1000, period: 'hour' }, expected: '30m' },
        { remaining: 0, limit: { count: 100, period: 'minute' }, expected: '' },
        { remaining: 500, limit: null, expected: '' },
    ])('estimates the time to send %o', ({ remaining, limit, expected }) => {
        expect(remainingSendDuration(remaining, limit as HogFlowEmailSendingRateLimitApi | null)).toBe(expected)
    })
})
