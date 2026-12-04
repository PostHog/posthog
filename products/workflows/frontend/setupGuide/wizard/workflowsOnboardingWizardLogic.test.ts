import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import { cleanup, fireEvent, render, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'
import { createElement } from 'react'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { maxMocks } from 'scenes/max/testUtils'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import type { MockResolverInfo, Mocks } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'
import type { PreflightStatus } from '~/types'

import { NewWorkflowAgent } from '../../Workflows/NewWorkflowAgent'
import type { WorkflowsOnboardingPath } from '../workflowsSetupGuideLogic'
import { onboardingWizardUrl } from './onboardingWizardSteps'
import { WizardTemplateStep } from './WizardTemplateStep'
import { workflowsOnboardingWizardLogic } from './workflowsOnboardingWizardLogic'

const EMAIL_CHANNEL = {
    id: 1,
    kind: 'email',
    display_name: 'hello@mail.example.com',
    icon_url: '',
    created_at: '',
    config: { email: 'hello@mail.example.com', verified: false },
}

const WELCOME_TEMPLATE = {
    id: 'welcome-template',
    name: 'Welcome new users',
    description: 'Send a welcome email after sign-up.',
    scope: 'global',
    tags: [],
    actions: [],
    edges: [],
}

const page = (results: unknown[]): { results: unknown[]; count: number; next: null } => ({
    results,
    count: results.length,
    next: null,
})

describe('workflowsOnboardingWizardLogic', () => {
    let logic: ReturnType<typeof workflowsOnboardingWizardLogic.build>

    const setJourneyFirstVariant = (variant: string | undefined): void => {
        featureFlagLogic.actions.setFeatureFlags(
            [],
            variant ? { [FEATURE_FLAGS.WORKFLOWS_WIZARD_JOURNEY_FIRST]: variant } : {}
        )
    }

    const enterWizard = async (path: WorkflowsOnboardingPath): Promise<void> => {
        router.actions.push(onboardingWizardUrl(path))
        await expectLogic(logic).toFinishAllListeners()
        await expectLogic(logic).delay(1)
    }

    const continueToTheEnd = async (): Promise<void> => {
        const steps = logic.values.stepKeys.length
        for (let step = logic.values.stepIndex; step < steps; step++) {
            expect(logic.values.continueDisabledReason).toBeNull()
            await expectLogic(logic, () => logic.actions.next()).toFinishAllListeners()
        }
    }

    beforeEach(() => {
        useMocks({
            get: {
                '/api/environments/:team_id/integrations': page([EMAIL_CHANNEL]),
                '/api/projects/:team_id/integrations': page([EMAIL_CHANNEL]),
                '/api/projects/:team_id/hog_flow_templates/': page([WELCOME_TEMPLATE]),
                '/api/environments/:team_id/hog_flow_templates/': page([WELCOME_TEMPLATE]),
                '/api/projects/:team_id/hog_flows/': page([]),
                '/api/environments/:team_id/hog_flows/': page([]),
                '/api/environments/:team_id/messaging_categories/': page([]),
                '/api/environments/:team_id/messaging_templates/': page([]),
                '/api/projects/:team_id/messaging_templates/': page([]),
            },
            patch: {
                '/api/environments/:team_id/': async ({ request }) => [
                    200,
                    { ...MOCK_DEFAULT_TEAM, ...((await request.json()) as object) },
                ],
            },
        })
        initKeaTests()
        jest.spyOn(posthog, 'getFeatureFlag').mockReturnValue(undefined)
    })

    afterEach(() => {
        cleanup()
        if (logic?.isMounted()) {
            logic.unmount()
        }
        jest.restoreAllMocks()
    })

    const BROADCAST_WIZARD = onboardingWizardUrl('broadcast')

    it.each<[string, WorkflowsOnboardingPath, string | undefined, string[], string, string]>([
        [
            'the test arm picks the journey before the connected email',
            'messaging',
            'test',
            ['journey', 'channel', 'domain', 'opt-outs', 'sending-rules'],
            'journey',
            BROADCAST_WIZARD,
        ],
        [
            'the test arm shows the broadcast before the connected email',
            'broadcast',
            'test',
            ['broadcast', 'channel', 'domain', 'opt-outs', 'sending-rules'],
            'broadcast',
            BROADCAST_WIZARD,
        ],
        [
            'the control arm sets up email first',
            'messaging',
            'control',
            ['channel', 'domain', 'opt-outs', 'sending-rules', 'journey'],
            'domain',
            urls.broadcastNew(),
        ],
        [
            'no flag sets up email first',
            'messaging',
            undefined,
            ['channel', 'domain', 'opt-outs', 'sending-rules', 'journey'],
            'domain',
            urls.broadcastNew(),
        ],
        [
            'the control arm sets up the broadcast email first',
            'broadcast',
            'control',
            ['channel', 'domain', 'opt-outs', 'sending-rules', 'broadcast'],
            'domain',
            urls.broadcastNew(),
        ],
        [
            'the test arm leaves automation alone',
            'automation',
            'test',
            ['template', 'connect', 'create'],
            'template',
            urls.broadcastNew(),
        ],
    ])('%s', async (_, path, variant, expectedSteps, landsOn, broadcastLink) => {
        setJourneyFirstVariant(variant)
        logic = workflowsOnboardingWizardLogic()
        logic.mount()

        await enterWizard(path)

        expect(logic.values.stepKeys).toEqual(expectedSteps)
        expect(logic.values.currentStep).toBe(landsOn)
        expect(logic.values.broadcastLinkUrl).toBe(broadcastLink)
    })

    it('opens the journey picked at the first step once the setup steps are done', async () => {
        setJourneyFirstVariant('test')
        logic = workflowsOnboardingWizardLogic()
        logic.mount()
        await enterWizard('messaging')
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.continueDisabledReason).toBe('Pick a template or start from scratch')
        expect(logic.values.suggestionsFirst).toBe(false)

        logic.actions.selectTemplate(WELCOME_TEMPLATE.id)
        await continueToTheEnd()

        expect(removeProjectIdIfPresent(router.values.location.pathname)).toBe(urls.workflowNew())
        expect(router.values.searchParams).toMatchObject({ templateId: WELCOME_TEMPLATE.id })
    })

    it('stays on the journey picked before the setup check finishes in the test arm', async () => {
        let releaseSetupCheck: () => void = () => {}
        const setupCheckHeld = new Promise<void>((resolve) => {
            releaseSetupCheck = resolve
        })
        const heldWorkflows = async (): Promise<[number, unknown]> => {
            await setupCheckHeld
            return [200, page([])]
        }
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/': heldWorkflows,
                '/api/environments/:team_id/hog_flows/': heldWorkflows,
            },
        })
        setJourneyFirstVariant('test')
        logic = workflowsOnboardingWizardLogic()
        logic.mount()
        router.actions.push(onboardingWizardUrl('messaging'))
        await expectLogic(logic).delay(1)
        expect(logic.values.stepDone).toBeNull()

        logic.actions.selectTemplate(WELCOME_TEMPLATE.id)
        releaseSetupCheck()
        await expectLogic(logic).toFinishAllListeners()
        await expectLogic(logic).delay(1)

        expect(logic.values.stepDone).not.toBeNull()
        expect(logic.values.currentStep).toBe('journey')
    })

    it.each<[string, string | undefined, string]>([
        ['keeps a later step when the journey is picked', WELCOME_TEMPLATE.id, 'domain'],
        ['sends a resume without a picked journey back to the pick', undefined, 'journey'],
    ])('%s when a test arm person reloads it', async (_, template, landsOn) => {
        setJourneyFirstVariant('test')
        logic = workflowsOnboardingWizardLogic()
        logic.mount()

        router.actions.push(onboardingWizardUrl('messaging', { step: 'domain', template }))
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.currentStep).toBe(landsOn)
        if (!template) {
            logic.actions.selectTemplate(WELCOME_TEMPLATE.id)
        }
        await continueToTheEnd()

        expect(router.values.searchParams).toMatchObject({ templateId: WELCOME_TEMPLATE.id })
    })

    it.each<[string, string, string, string | null, string | null]>([
        ['waits for the picked journey to load', 'test', WELCOME_TEMPLATE.id, 'Loading your journey', null],
        [
            'sends a missing journey back to the pick',
            'test',
            'gone',
            'Loading your journey',
            'Go back and pick your first journey',
        ],
        ['leaves the control arm free to continue to its pick', 'control', 'gone', null, null],
    ])('%s when a person reloads the sending rules', async (_, variant, template, whileLoading, afterLoading) => {
        let releaseTemplates: () => void = () => {}
        const templatesHeld = new Promise<void>((resolve) => {
            releaseTemplates = resolve
        })
        const heldTemplates = async (): Promise<[number, unknown]> => {
            await templatesHeld
            return [200, page([WELCOME_TEMPLATE])]
        }
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flow_templates/': heldTemplates,
                '/api/environments/:team_id/hog_flow_templates/': heldTemplates,
            },
        })
        setJourneyFirstVariant(variant)
        logic = workflowsOnboardingWizardLogic()
        logic.mount()

        router.actions.push(onboardingWizardUrl('messaging', { step: 'sending-rules', template }))
        await expectLogic(logic).delay(1)
        expect(logic.values.currentStep).toBe('sending-rules')
        expect(logic.values.continueDisabledReason).toBe(whileLoading)
        releaseTemplates()
        await expectLogic(logic).toFinishAllListeners()
        await expectLogic(logic).delay(1)

        expect(logic.values.continueDisabledReason).toBe(afterLoading)
    })

    it('keeps the arm for the run when the flags change mid-run', async () => {
        setJourneyFirstVariant('test')
        logic = workflowsOnboardingWizardLogic()
        logic.mount()
        await enterWizard('messaging')
        logic.actions.selectTemplate(WELCOME_TEMPLATE.id)
        await expectLogic(logic, () => logic.actions.next()).toFinishAllListeners()

        setJourneyFirstVariant('control')
        await expectLogic(logic, () => logic.actions.next()).toFinishAllListeners()

        expect(logic.values.stepKeys).toEqual(['journey', 'channel', 'domain', 'opt-outs', 'sending-rules'])
        expect(logic.values.currentStep).toBe('domain')

        router.actions.push(onboardingWizardUrl('messaging', { step: 'channel', template: WELCOME_TEMPLATE.id }))
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.stepKeys).toEqual(['journey', 'channel', 'domain', 'opt-outs', 'sending-rules'])
        expect(logic.values.currentStep).toBe('channel')
    })

    it('stays on the sending rules when they fail to save at the end of the test arm', async () => {
        useMocks({ patch: { '/api/environments/:team_id/': () => [500, { detail: 'Something went wrong' }] } })
        setJourneyFirstVariant('test')
        logic = workflowsOnboardingWizardLogic()
        logic.mount()
        await enterWizard('messaging')
        logic.actions.selectTemplate(WELCOME_TEMPLATE.id)

        await continueToTheEnd()
        await expectLogic(teamLogic).toFinishAllListeners()

        expect(logic.values.currentStep).toBe('sending-rules')
        expect(removeProjectIdIfPresent(router.values.location.pathname)).toBe(urls.workflows('onboarding'))
    })

    function heldTeamSave(): { mocks: Mocks; releaseSave: () => void } {
        let releaseSave: () => void = () => {}
        const saveHeld = new Promise<void>((resolve) => {
            releaseSave = resolve
        })
        const mocks: Mocks = {
            patch: {
                '/api/environments/:team_id/': async ({ request }: MockResolverInfo) => {
                    const body = (await request.json()) as object
                    if ('workflows_config' in body) {
                        await saveHeld
                    }
                    return [200, { ...MOCK_DEFAULT_TEAM, ...body }]
                },
            },
        }
        return { mocks, releaseSave }
    }

    async function reachSendingRules(variant: string = 'test'): Promise<void> {
        setJourneyFirstVariant(variant)
        logic = workflowsOnboardingWizardLogic()
        logic.mount()
        await enterWizard('messaging')
        logic.actions.selectTemplate(WELCOME_TEMPLATE.id)
        while (logic.values.currentStep !== 'sending-rules') {
            await expectLogic(logic, () => logic.actions.next()).toFinishAllListeners()
        }
    }

    it.each<[string, string, string | null, string, string, string]>([
        [
            'the test arm locks the sending rules while they save, then opens the pick',
            'test',
            'Saving your sending rules',
            'sending-rules',
            'sending-rules',
            urls.workflowNew(),
        ],
        [
            'the control arm keeps the sending rules open and moves on while they save',
            'control',
            null,
            'journey',
            'journey',
            urls.workflows('onboarding'),
        ],
    ])('%s', async (_, variant, lockedReason, stepWhileSaving, stepAfterSave, pathnameAfterSave) => {
        const { mocks, releaseSave } = heldTeamSave()
        useMocks(mocks)
        await reachSendingRules(variant)

        logic.actions.next()
        expect(logic.values.sendingRulesDisabledReason).toBe(lockedReason)
        expect(logic.values.currentStep).toBe(stepWhileSaving)
        releaseSave()
        await expectLogic(teamLogic).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.sendingRulesDisabledReason).toBeNull()
        expect(removeProjectIdIfPresent(router.values.location.pathname)).toBe(pathnameAfterSave)
        expect(logic.values.currentStep).toBe(stepAfterSave)
    })

    it('stays on the sending rules when another team save returns during their save', async () => {
        const { mocks, releaseSave } = heldTeamSave()
        useMocks(mocks)
        await reachSendingRules()

        logic.actions.next()
        teamLogic.actions.updateCurrentTeam({ timezone: 'Europe/Berlin' })
        await waitFor(() => expect(teamLogic.values.currentTeam?.timezone).toBe('Europe/Berlin'))
        releaseSave()
        await expectLogic(teamLogic).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.currentStep).toBe('sending-rules')
        expect(removeProjectIdIfPresent(router.values.location.pathname)).toBe(urls.workflows('onboarding'))
    })

    it.each<[string, () => void, string]>([
        ['goes back a step', () => logic.actions.back(), 'opt-outs'],
        ['opens another wizard', () => router.actions.push(onboardingWizardUrl('broadcast')), 'broadcast'],
    ])('stays in the wizard when a person %s while the sending rules save', async (_, leave, landsOn) => {
        const { mocks, releaseSave } = heldTeamSave()
        useMocks(mocks)
        await reachSendingRules()

        logic.actions.next()
        leave()
        releaseSave()
        await expectLogic(teamLogic).toFinishAllListeners()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.currentStep).toBe(landsOn)
        expect(removeProjectIdIfPresent(router.values.location.pathname)).toBe(urls.workflows('onboarding'))
    })

    it('opens the broadcast editor after the setup steps in the test arm', async () => {
        setJourneyFirstVariant('test')
        logic = workflowsOnboardingWizardLogic()
        logic.mount()
        await enterWizard('broadcast')

        await continueToTheEnd()

        expect(removeProjectIdIfPresent(router.values.location.pathname)).toBe(urls.broadcastNew())
    })

    const AI_FIRST_FLAGS = [
        FEATURE_FLAGS.WORKFLOWS_AI_FIRST_NEW,
        FEATURE_FLAGS.PHAI_SCENE_AUTO_OPEN,
        FEATURE_FLAGS.PHAI_SANDBOX_MODE,
    ]

    const setAiFirstFlags = (flags: string[]): void => {
        featureFlagLogic.actions.setFeatureFlags(flags, {
            ...Object.fromEntries(flags.map((flag) => [flag, true])),
            [FEATURE_FLAGS.WORKFLOWS_WIZARD_JOURNEY_FIRST]: 'test',
        })
    }

    const enterJourneyStep = async (cloud: boolean): Promise<HTMLElement> => {
        logic = workflowsOnboardingWizardLogic()
        logic.mount()
        router.actions.push(onboardingWizardUrl('messaging', { step: 'journey' }))
        await expectLogic(logic).toFinishAllListeners()
        preflightLogic.actions.loadPreflightSuccess({ cloud, is_debug: false } as PreflightStatus)
        expect(logic.values.currentStep).toBe('journey')
        return render(createElement(WizardTemplateStep)).container
    }

    const shown = (container: HTMLElement, dataAttr: string): boolean =>
        container.querySelector(`[data-attr="workflows-onboarding-wizard-${dataAttr}"]`) !== null

    it.each<[string, boolean, string[], boolean, boolean, boolean]>([
        ['self-hosted without PostHog AI', false, [], false, false, false],
        ['Cloud without PostHog AI', true, [], false, true, true],
        ['Cloud with PostHog AI', true, AI_FIRST_FLAGS, true, true, true],
    ])('the journey step offers only AI paths that work: %s', async (_, cloud, flags, inApp, agentPrompt, box) => {
        setAiFirstFlags(flags)
        const container = await enterJourneyStep(cloud)

        expect({
            box: shown(container, 'ai-entry'),
            inApp: shown(container, 'build-with-ai'),
            agentPrompt: shown(container, 'agent-prompt'),
        }).toEqual({ box, inApp, agentPrompt })
    })

    it('the agent menu leaves out the launchers that pass the prompt in a URL', async () => {
        setAiFirstFlags([])
        const container = await enterJourneyStep(true)

        await userEvent.click(container.querySelector('[aria-label="Open prompt in an agent"]')!)

        const menu = await waitFor(() => {
            const items = Array.from(document.querySelectorAll('[role="menuitem"]'), (item) => item.textContent)
            expect(items.length).toBeGreaterThan(0)
            return items.join('|')
        })
        expect(menu).toContain('Codex')
        expect(menu).not.toContain('Claude Code on the web')
        expect(menu).not.toContain('Cursor')
    })

    it('copying the prompt puts the description, the draft-only rule and the project on the clipboard', async () => {
        setAiFirstFlags([])
        const writeText = jest.fn().mockResolvedValue(undefined)
        const clipboard = Object.getOwnPropertyDescriptor(navigator, 'clipboard')
        Object.defineProperty(navigator, 'clipboard', { value: { writeText }, configurable: true })
        try {
            const container = await enterJourneyStep(true)
            fireEvent.change(container.querySelector('[data-attr="workflows-onboarding-wizard-ai-description"]')!, {
                target: { value: 'Welcome new signups' },
            })

            fireEvent.click(container.querySelector('button[data-attr="workflows-onboarding-wizard-agent-prompt"]')!)

            await waitFor(() => expect(writeText).toHaveBeenCalled())
            const copied: string = writeText.mock.calls[0][0]
            expect(copied).toContain('Build a PostHog workflow that does this: Welcome new signups')
            expect(copied).toContain('Do not launch it.')
            expect(copied).toContain(`use the PostHog MCP server in PostHog project ${MOCK_DEFAULT_TEAM.id}`)
        } finally {
            if (clipboard) {
                Object.defineProperty(navigator, 'clipboard', clipboard)
            } else {
                delete (navigator as { clipboard?: Clipboard }).clipboard
            }
        }
    })

    it.each([
        ['fills the composer with the description', '  Welcome new signups  ', 'Welcome new signups'],
        ['opens an empty composer without one', '   ', ''],
    ])(
        'building with PostHog AI %s after the wizard unmounts, with no exposure before the click',
        async (_, description, prompt) => {
            useMocks(maxMocks)
            setAiFirstFlags(AI_FIRST_FLAGS)
            const capture = jest.spyOn(posthog, 'capture')
            const recordExposure = jest.spyOn(posthog, 'getFeatureFlag').mockReturnValue(undefined)
            const aiFirstExposures = (): number =>
                capture.mock.calls.filter(
                    ([event, properties]) =>
                        event === '$feature_flag_called' &&
                        properties?.$feature_flag === FEATURE_FLAGS.WORKFLOWS_AI_FIRST_NEW
                ).length +
                recordExposure.mock.calls.filter(([flag]) => flag === FEATURE_FLAGS.WORKFLOWS_AI_FIRST_NEW).length
            const wizard = await enterJourneyStep(true)

            expect(shown(wizard, 'build-with-ai')).toBe(true)

            fireEvent.change(wizard.querySelector('[data-attr="workflows-onboarding-wizard-ai-description"]')!, {
                target: { value: description },
            })
            expect(aiFirstExposures()).toBe(0)
            await expectLogic(logic, () => {
                fireEvent.click(wizard.querySelector('[data-attr="workflows-onboarding-wizard-build-with-ai"]')!)
            }).toFinishAllListeners()

            expect(aiFirstExposures()).toBeGreaterThan(0)
            expect(removeProjectIdIfPresent(router.values.location.pathname)).toBe(urls.workflowNew())
            expect(router.values.searchParams).toEqual({ mode: 'ai' })
            expect(capture).toHaveBeenCalledWith('workflows onboarding wizard step completed', {
                path: 'messaging',
                step: 'journey',
                skipped: false,
            })
            expect(capture).toHaveBeenCalledWith('workflows onboarding wizard finished', {
                path: 'messaging',
                template_id: 'posthog_ai',
            })

            cleanup()
            logic.unmount()
            const { container } = render(createElement(NewWorkflowAgent))
            await waitFor(() =>
                expect(container.querySelector<HTMLTextAreaElement>('[data-attr="task-composer-input"]')?.value).toBe(
                    prompt
                )
            )
        }
    )

    let sdkRuns = 0

    function recordCapturedExposures(variant: string): { mocks: Mocks; exposures: { variant: string | undefined }[] } {
        const exposures: { variant: string | undefined }[] = []
        const recordCapture = async ({ request }: MockResolverInfo): Promise<[number, unknown]> => {
            const { batch } = (await request.json()) as {
                batch: { event: string; properties: Record<string, string | undefined> }[]
            }
            for (const event of batch) {
                if (
                    event.event === '$feature_flag_called' &&
                    event.properties.$feature_flag === FEATURE_FLAGS.WORKFLOWS_WIZARD_JOURNEY_FIRST
                ) {
                    exposures.push({ variant: event.properties.$feature_flag_response })
                }
            }
            return [200, { status: 'Ok' }]
        }
        sdkRuns += 1
        const sdk = jest.requireActual('posthog-js').default.init(
            `phc_exposure_${sdkRuns}`,
            {
                api_host: window.location.origin,
                autocapture: false,
                capture_pageview: false,
                capture_pageleave: false,
                disable_session_recording: true,
                disable_surveys: true,
                advanced_disable_flags: true,
                disable_compression: true,
                request_batching: false,
                api_transport: 'XHR',
                persistence: 'memory',
                bootstrap: { featureFlags: { [FEATURE_FLAGS.WORKFLOWS_WIZARD_JOURNEY_FIRST]: variant } },
            },
            `wizard-exposure-${sdkRuns}`
        )
        jest.mocked(posthog.getFeatureFlag).mockImplementation((flag, options) => sdk.getFeatureFlag(flag, options))
        return { mocks: { post: { '/e/': recordCapture } }, exposures }
    }

    it.each<[WorkflowsOnboardingPath, string, string[], boolean]>([
        ['messaging', 'test', ['test'], true],
        ['messaging', 'control', ['control'], false],
        ['broadcast', 'test', ['test'], true],
        ['broadcast', 'control', ['control'], false],
        ['automation', 'test', [], false],
    ])(
        'sends the exposure when a person enters the %s wizard in the %s arm',
        async (path, variant, sentVariants, journeyFirst) => {
            setJourneyFirstVariant(variant)
            const { mocks, exposures } = recordCapturedExposures(variant)
            useMocks(mocks)
            logic = workflowsOnboardingWizardLogic()
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            expect(exposures).toEqual([])

            await enterWizard(path)

            await waitFor(() => expect(exposures.map((exposure) => exposure.variant)).toEqual(sentVariants))
            expect(logic.values.journeyFirst).toBe(journeyFirst)
        }
    )
})
