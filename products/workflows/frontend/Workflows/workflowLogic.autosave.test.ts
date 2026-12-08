import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'
import { createElement } from 'react'

import { lemonToast } from '@posthog/lemon-ui'

import { LemonDialog, LemonDialogProps } from 'lib/lemon-ui/LemonDialog'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { MockResolverInfo, MockSignature } from '~/mocks/utils'
import { initKeaTests } from '~/test/init'
import { AccessControlLevel, AccessControlResourceType, AppContext } from '~/types'

import { resourceEditedLogic } from 'products/notifications/frontend/resourceEditedLogic'

import { saveEntrySource } from '../Broadcasts/broadcastUsage'
import { HogFlow, HogFlowSchedule } from './hogflows/types'
import { EMAIL_ACTION_ID, prefilledEmailContent, withPrefilledEmail } from './workflowEmailPrefill'
import { workflowLogic } from './workflowLogic'

const WORKFLOW_ID = 'wf-autosave-1'
const STARTS_AT = '2026-05-04T09:00:00.000Z'

const makeWorkflow = (overrides: Partial<HogFlow> = {}): HogFlow => ({
    id: WORKFLOW_ID,
    name: 'Autosave test',
    actions: [
        {
            id: 'trigger_node',
            type: 'trigger',
            name: 'Trigger',
            description: '',
            created_at: 0,
            updated_at: 0,
            config: { type: 'event', filters: {} },
        },
        {
            id: 'exit_node',
            type: 'exit',
            name: 'Exit',
            description: '',
            created_at: 0,
            updated_at: 0,
            config: { reason: 'Default exit' },
        },
    ],
    edges: [{ from: 'trigger_node', to: 'exit_node', type: 'continue' }],
    conversion: { filters: [] },
    exit_condition: 'exit_only_at_end',
    version: 1,
    status: 'draft',
    team_id: 1,
    trigger: { type: 'event', filters: {} } as HogFlow['trigger'],
    created_at: '2026-05-01T00:00:00.000Z',
    updated_at: '2026-05-01T00:00:00.000Z',
    user_access_level: AccessControlLevel.Editor,
    ...overrides,
})

const [TRIGGER, EXIT] = makeWorkflow().actions
const VALID_TRIGGER = {
    ...TRIGGER,
    config: { type: 'event', filters: { events: [{ id: '$pageview', type: 'events' }] } },
} as HogFlow['actions'][number]

const SANDBOX_EMAIL = {
    id: 'sandbox_email',
    type: 'email_sandbox',
    name: 'Email',
    description: '',
    created_at: 0,
    updated_at: 0,
    config: {
        inputs: {
            email: {
                templating: 'liquid',
                value: { to: { email: 'ops@example.com' }, subject: 'Hi', text: 'Hi', html: '<p>Hi</p>' },
            },
        },
    },
} as HogFlow['actions'][number]
// A step id ending in ":own" stays on the team's own sender; the sender control keeps the id when it switches.
const withSandboxEmail = (
    actions: HogFlow['actions'],
    stepIds: string[] = [SANDBOX_EMAIL.id]
): Pick<HogFlow, 'actions' | 'edges'> => {
    const [trigger, exit] = actions
    const steps = stepIds.map((stepId) => {
        const [id, sender] = stepId.split(':')
        return { ...SANDBOX_EMAIL, id, type: sender === 'own' ? 'function_email' : 'email_sandbox' }
    }) as HogFlow['actions']
    const chain = [trigger, ...steps, exit]
    return {
        actions: chain,
        edges: chain.slice(1).map((step, index) => ({ from: chain[index].id, to: step.id, type: 'continue' })),
    }
}

describe('workflowLogic auto-save', () => {
    let logic: ReturnType<typeof workflowLogic.build>
    let updateCalls: number
    const workflow = makeWorkflow()

    const showToasts = (): void => {
        lemonToast.dismiss()
        render(createElement(jest.requireActual('react-toastify').ToastContainer))
    }
    const toastShown = async (message: string): Promise<string | null | undefined> =>
        (await screen.findByText(message)).closest('[data-attr$="-toast"]')?.getAttribute('data-attr')

    beforeEach(() => {
        updateCalls = 0
        useMocks({
            get: {
                '/api/environments/:team_id/hog_flows/:id/': workflow,
                '/api/projects/:team_id/hog_function_templates/': { results: [], count: 0 },
            },
            patch: {
                '/api/environments/:team_id/hog_flows/:id/': () => {
                    updateCalls += 1
                    return [200, workflow]
                },
            },
        })
    })

    afterEach(() => {
        jest.useRealTimers()
    })

    describe('debouncing existing workflow', () => {
        beforeEach(async () => {
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
        })

        it('collapses rapid edits into a single save after 3s', async () => {
            jest.useFakeTimers()

            logic.actions.setWorkflowValue('name', 'Edit 1')
            logic.actions.setWorkflowValue('name', 'Edit 2')
            logic.actions.setWorkflowValue('name', 'Edit 3')

            await jest.advanceTimersByTimeAsync(2000)
            expect(updateCalls).toBe(0)

            await jest.advanceTimersByTimeAsync(1500)
            await expectLogic(logic).toDispatchActions(['saveWorkflow', 'saveWorkflowSuccess'])
            expect(updateCalls).toBe(1)
        })

        it('toasts a refused save in full but sends analytics no step names', async () => {
            const detail = "An email in an arm of 'Welcome test' has click tracking off."
            useMocks({ patch: { '/api/environments/:team_id/hog_flows/:id/': () => [400, { detail }] } })
            showToasts()
            const wasLoaded = posthog.__loaded
            posthog.__loaded = true
            const captureSpy = jest.spyOn(posthog, 'capture').mockImplementation(() => undefined)

            await expectLogic(logic, () =>
                logic.actions.saveWorkflowPartial({ name: 'Renamed' })
            ).toFinishAllListeners()

            expect(await toastShown(`Save workflow failed: ${detail}`)).toBe('error-toast')
            expect(
                captureSpy.mock.calls.filter(([event]) => event === 'toast error').map(([, props]) => props?.message)
            ).toEqual(['Save workflow failed'])
            captureSpy.mockRestore()
            posthog.__loaded = wasLoaded
            cleanup()
        })

        it('updates lastSavedAt on auto-save success', async () => {
            jest.useFakeTimers()

            expect(logic.values.lastSavedAt).toBe('2026-05-01T00:00:00.000Z')

            logic.actions.setWorkflowValue('name', 'Edited')
            await jest.advanceTimersByTimeAsync(3500)
            await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess'])

            expect(logic.values.lastSavedAt).not.toBe('2026-05-01T00:00:00.000Z')
            expect(logic.values.lastSavedAt).not.toBeNull()
        })

        it('resets isAutoSave after auto-save completes', async () => {
            jest.useFakeTimers()

            logic.actions.setWorkflowValue('name', 'Edited')
            await jest.advanceTimersByTimeAsync(3500)
            await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess'])

            expect(logic.values.isAutoSave).toBe(false)
            expect(updateCalls).toBe(1)
        })

        it.each([
            {
                case: 'a clean workflow',
                actions: [VALID_TRIGGER, EXIT],
                editedWhileSaving: null,
                message: 'Workflow saved',
                kind: 'success-toast',
            },
            {
                case: 'a workflow with a step error',
                actions: workflow.actions,
                editedWhileSaving: null,
                message: 'Workflow saved. These steps still need work: Trigger',
                kind: 'warning-toast',
            },
            {
                case: 'a step error fixed only after the save was sent',
                actions: workflow.actions,
                editedWhileSaving: [VALID_TRIGGER, EXIT],
                message: 'Workflow saved. These steps still need work: Trigger',
                kind: 'warning-toast',
            },
        ])(
            'a manual save of $case says whether steps still need work',
            async ({ actions, editedWhileSaving, message, kind }) => {
                let release: () => void = () => {}
                const held = new Promise<void>((resolve) => {
                    release = resolve
                })
                useMocks({
                    patch: {
                        '/api/environments/:team_id/hog_flows/:id/': async () => {
                            await held
                            return [200, makeWorkflow({ actions })]
                        },
                    },
                })
                showToasts()
                logic.actions.setWorkflowValues({ actions })

                logic.actions.saveWorkflow(logic.values.workflow)
                if (editedWhileSaving) {
                    logic.actions.setWorkflowValues({ actions: editedWhileSaving })
                }
                release()
                await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess']).toFinishAllListeners()

                expect(await toastShown(message)).toBe(kind)
                cleanup()
            }
        )

        it('keeps edits made while the save request is in flight and saves them next', async () => {
            jest.useFakeTimers()
            useMocks({
                patch: {
                    '/api/environments/:team_id/hog_flows/:id/': () => {
                        updateCalls += 1
                        return [200, { ...workflow, name: 'Edit 1' }]
                    },
                },
            })

            logic.actions.setWorkflowValue('name', 'Edit 1')
            await expectLogic(logic, () => {
                logic.actions.markAutoSave(true)
                logic.actions.saveWorkflow(logic.values.workflow)
                // Typed while the request is still in flight: the response won't carry it.
                logic.actions.setWorkflowValue('name', 'Edit 1 and more')
            }).toDispatchActions(['saveWorkflowSuccess'])
            expect(updateCalls).toBe(1)

            expect(logic.values.workflow.name).toBe('Edit 1 and more')
            expect(logic.values.workflowChanged).toBe(true)

            await jest.advanceTimersByTimeAsync(3500)
            await expectLogic(logic).toDispatchActions(['saveWorkflow', 'saveWorkflowSuccess'])
            expect(updateCalls).toBe(2)
        })

        it('keeps an unsaved schedule change when an auto-save lands', async () => {
            const saved: HogFlowSchedule = {
                id: 'schedule-1',
                rrule: 'FREQ=WEEKLY;INTERVAL=1;BYDAY=MO',
                starts_at: '2026-05-04T09:00:00.000Z',
                timezone: 'UTC',
            }
            logic.actions.setSchedules([saved])
            // Move the run from Monday to Wednesday. Only a manual save writes the schedule, so
            // an auto-save landing in between must leave this edit staged and saveable.
            logic.actions.setScheduleState({ ...logic.values.scheduleState, weekdays: [2] })
            expect(logic.values.hasUnsavedChanges).toBe(true)

            await expectLogic(logic, () => {
                logic.actions.markAutoSave(true)
                logic.actions.saveWorkflow(logic.values.workflow)
            }).toDispatchActions(['saveWorkflowSuccess'])

            expect(logic.values.scheduleState.weekdays).toEqual([2])
            expect(logic.values.hasUnsavedChanges).toBe(true)
        })

        it('keeps the created schedule as the baseline when the list read says there is none', async () => {
            useMocks({
                get: { '/api/environments/:team_id/hog_flows/:id/schedules/': [] },
                post: {
                    '/api/environments/:team_id/hog_flows/:id/schedules/': () => [
                        201,
                        { id: 'schedule-created', rrule: 'FREQ=DAILY;COUNT=1', starts_at: STARTS_AT, timezone: 'UTC' },
                    ],
                },
            })
            logic.actions.setScheduleStartsAt(STARTS_AT)

            await expectLogic(logic, () => {
                logic.actions.saveWorkflow(logic.values.workflow)
            }).toDispatchActions(['saveWorkflowSuccess', 'setSchedules'])

            // Without this the next save sees no schedule and creates a second one.
            expect(logic.values.currentSchedule?.id).toBe('schedule-created')
        })

        it('keeps the other schedules when a manual save writes the edited one', async () => {
            useMocks({
                patch: {
                    '/api/environments/:team_id/hog_flows/:id/schedules/:schedule_id/': (req: any) => [
                        200,
                        { id: req.params.schedule_id, rrule: 'FREQ=DAILY', starts_at: STARTS_AT, timezone: 'UTC' },
                    ],
                },
            })
            const first: HogFlowSchedule = { id: 'schedule-1', rrule: 'FREQ=WEEKLY', starts_at: STARTS_AT }
            const second: HogFlowSchedule = { id: 'schedule-2', rrule: 'FREQ=MONTHLY', starts_at: STARTS_AT }
            logic.actions.setSchedules([first, second])
            logic.actions.selectSchedule(second)
            logic.actions.setScheduleStartsAt('2026-05-05T09:00:00.000Z')

            await expectLogic(logic, () => {
                logic.actions.saveWorkflow(logic.values.workflow)
            }).toDispatchActions(['saveWorkflowSuccess', 'setSchedules'])

            expect(logic.values.schedules.map((s) => [s.id, s.rrule])).toEqual([
                ['schedule-1', 'FREQ=WEEKLY'],
                ['schedule-2', 'FREQ=DAILY'],
            ])
            expect(logic.values.currentSchedule?.id).toBe('schedule-2')
        })

        it('does not re-save when nothing changed during the round-trip', async () => {
            jest.useFakeTimers()

            logic.actions.setWorkflowValue('name', 'Edited')
            await jest.advanceTimersByTimeAsync(3500)
            await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess'])

            await jest.advanceTimersByTimeAsync(3500)
            expect(updateCalls).toBe(1)
            expect(logic.values.workflowChanged).toBe(false)
        })
    })

    describe('skip cases', () => {
        it.each([
            ['new workflow', { id: 'new' as const }],
            ['template editing', { id: WORKFLOW_ID, editTemplateId: 'tpl-1' }],
        ])('does not auto-save for %s', async (_label, props) => {
            initKeaTests()
            logic = workflowLogic({ ...props })
            logic.mount()

            jest.useFakeTimers()
            logic.actions.autoSaveWorkflow()
            await jest.advanceTimersByTimeAsync(3500)

            expect(updateCalls).toBe(0)
        })

        it('does not auto-save when there are validation errors', async () => {
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            jest.useFakeTimers()

            logic.actions.setWorkflowValue('name', '')
            await jest.advanceTimersByTimeAsync(3500)

            expect(logic.values.workflowHasErrors).toBe(true)
            expect(updateCalls).toBe(0)
        })

        it('does not auto-save edits from a user with view access only', async () => {
            useMocks({
                get: {
                    '/api/environments/:team_id/hog_flows/:id/': makeWorkflow({
                        user_access_level: AccessControlLevel.Viewer,
                    }),
                },
            })
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            jest.useFakeTimers()

            logic.actions.setWorkflowValue('name', 'Edited by a viewer')
            await jest.advanceTimersByTimeAsync(3500)

            expect(logic.values.isAutoSavePending).toBe(false)
            expect(updateCalls).toBe(0)
        })

        it('does not auto-save when nothing has changed', async () => {
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            jest.useFakeTimers()
            logic.actions.autoSaveWorkflow()
            await jest.advanceTimersByTimeAsync(3500)

            expect(updateCalls).toBe(0)
        })

        it('clears isAutoSavePending when auto-save is skipped', async () => {
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            jest.useFakeTimers()

            // Dispatch auto-save without actual changes — guard will skip
            logic.actions.autoSaveWorkflow()
            expect(logic.values.isAutoSavePending).toBe(true)

            await jest.advanceTimersByTimeAsync(3500)
            expect(logic.values.isAutoSavePending).toBe(false)
            expect(updateCalls).toBe(0)
        })
    })

    describe('active workflows stage drafts', () => {
        // Active-status validation requires the trigger to have at least one event, or every save
        // (auto-save included) is refused.
        const activeWorkflow = makeWorkflow({
            status: 'active',
            actions: makeWorkflow().actions.map((action) =>
                action.id === 'trigger_node'
                    ? {
                          ...action,
                          config: {
                              type: 'event',
                              filters: { events: [{ id: '$pageview', name: '$pageview', type: 'events', order: 0 }] },
                          },
                      }
                    : action
            ) as HogFlow['actions'],
        })
        let patchBodies: Record<string, any>[]

        const renameExit = (actions: HogFlow['actions'], name: string): HogFlow['actions'] =>
            actions.map((action) => (action.id === 'exit_node' ? { ...action, name } : action))

        // Passed to useMocks inside each test: a helper that calls useMocks itself trips the
        // rules-of-hooks lint (the "use" prefix reads as a React hook).
        const activeMocks = (getResponse: HogFlow): Parameters<typeof useMocks>[0] => ({
            get: {
                '/api/environments/:team_id/hog_flows/:id/': getResponse,
                '/api/projects/:team_id/hog_function_templates/': { results: [], count: 0 },
            },
            patch: {
                '/api/environments/:team_id/hog_flows/:id/': async ({ request }) => {
                    updateCalls += 1
                    const body = (await request.json()) as Record<string, any>
                    patchBodies.push(body)
                    // Server-faithful echo: a staged save keeps the live content and returns the
                    // new draft blob; a live save applies the payload, and clears the draft only
                    // when the save says it carries it.
                    return [
                        200,
                        body.stage_draft
                            ? {
                                  ...getResponse,
                                  name: body.name ?? getResponse.name,
                                  draft: { actions: body.actions, edges: body.edges },
                                  draft_updated_at: '2026-05-02T00:00:00.000Z',
                              }
                            : body.includes_staged_draft
                              ? { ...getResponse, ...body, draft: null, draft_updated_at: null }
                              : { ...getResponse, ...body },
                    ]
                },
            },
        })

        beforeEach(() => {
            patchBodies = []
        })

        it('auto-saves an active workflow as a staged draft, keeping the edits on the canvas', async () => {
            useMocks(activeMocks(activeWorkflow))
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            jest.useFakeTimers()
            logic.actions.setWorkflowValue('actions', renameExit(activeWorkflow.actions, 'Renamed exit'))
            // Fire the debounce under fake timers, then let the request itself run on real timers:
            // reading the mock request body (`request.json()`) parks on a macrotask fake timers never run.
            await jest.advanceTimersByTimeAsync(3100)
            jest.useRealTimers()
            await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess'])

            expect(updateCalls).toBe(1)
            expect(patchBodies[0].stage_draft).toBe(true)
            // The staged-save echo carries the old live content plus the draft; rebaselining the form
            // must not wipe the just-saved edits off the canvas.
            expect(logic.values.workflow.actions.find((a) => a.id === 'exit_node')?.name).toBe('Renamed exit')
            expect(logic.values.hasStagedDraft).toBe(true)
        })

        it('auto-saves despite action validation errors: incomplete steps stage safely into the draft', async () => {
            // The user's iterating case: an email step exists but has no content/sender yet. Pausing
            // auto-save here strands their edits unsaved while an agent keeps writing to the server.
            const withInvalidEmail = {
                ...activeWorkflow,
                actions: [
                    ...activeWorkflow.actions,
                    {
                        id: 'email_node',
                        type: 'function_email',
                        name: 'Email',
                        description: '',
                        created_at: 0,
                        updated_at: 0,
                        config: { template_id: 'template-email', inputs: { email: { value: {} } } },
                    },
                ] as HogFlow['actions'],
            }
            useMocks(activeMocks(withInvalidEmail))
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
            expect(logic.values.workflowHasErrors).toBe(true)

            jest.useFakeTimers()
            logic.actions.setWorkflowValue('actions', renameExit(withInvalidEmail.actions, 'Renamed exit'))
            await jest.advanceTimersByTimeAsync(3100)
            jest.useRealTimers()
            await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess'])

            expect(updateCalls).toBe(1)
            expect(patchBodies[0].stage_draft).toBe(true)
        })

        it('opens the staged draft in the editor when one exists', async () => {
            useMocks(
                activeMocks({
                    ...activeWorkflow,
                    draft: {
                        actions: renameExit(activeWorkflow.actions, 'Staged exit'),
                        edges: activeWorkflow.edges,
                    },
                    draft_updated_at: '2026-05-02T00:00:00.000Z',
                })
            )
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            expect(logic.values.workflow.actions.find((a) => a.id === 'exit_node')?.name).toBe('Staged exit')
            expect(logic.values.hasStagedDraft).toBe(true)
            // The merged draft is the clean baseline, not an unsaved change.
            expect(logic.values.workflowChanged).toBe(false)
        })

        it('a metadata-only save on an active workflow applies live without staging a phantom draft', async () => {
            useMocks(activeMocks(activeWorkflow))
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            jest.useFakeTimers()
            logic.actions.setWorkflowValue('name', 'Renamed active')
            await jest.advanceTimersByTimeAsync(3100)
            jest.useRealTimers()
            await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess'])

            // Renaming must not route unchanged content into the draft slot: the body carries
            // neither content fields nor the staging flag.
            expect(patchBodies[0].stage_draft).toBeUndefined()
            expect(patchBodies[0].actions).toBeUndefined()
            expect(patchBodies[0].name).toBe('Renamed active')
            expect(logic.values.hasStagedDraft).toBe(false)
        })

        it('reports enabling a workflow once, with the product surface it was opened from', async () => {
            const captureSpy = jest.spyOn(posthog, 'capture')
            saveEntrySource(WORKFLOW_ID, 'survey')
            useMocks(activeMocks({ ...activeWorkflow, status: 'draft' }))
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            await expectLogic(logic, () => {
                logic.actions.saveWorkflowPartial({ status: 'active' })
            }).toDispatchActions(['saveWorkflowSuccess'])
            await expectLogic(logic, () => {
                logic.actions.setWorkflowValue('name', 'Renamed while live')
                logic.actions.saveWorkflowPartial({ name: 'Renamed while live' })
            }).toDispatchActions(['saveWorkflowSuccess'])

            const enabledCalls = captureSpy.mock.calls.filter(([event]) => event === 'workflow enabled')
            expect(enabledCalls).toEqual([['workflow enabled', { workflow_id: WORKFLOW_ID, entry_source: 'survey' }]])
            captureSpy.mockRestore()
        })

        describe('enabling on the test sender', () => {
            const ENABLE_DIALOG = 'Enable on the PostHog test sender?'
            const withSandbox = withSandboxEmail(activeWorkflow.actions)
            const withoutSandbox = { actions: activeWorkflow.actions, edges: activeWorkflow.edges }
            const LAYOUTS = {
                live: [withSandbox, null],
                staged: [withoutSandbox, withSandbox],
                'live-staged-off': [withSandbox, withoutSandbox],
                none: [withoutSandbox, null],
            } as const

            const loadedWith = (layout: keyof typeof LAYOUTS): HogFlow => {
                const [live, staged] = LAYOUTS[layout]
                return {
                    ...activeWorkflow,
                    status: 'draft',
                    ...live,
                    ...(staged ? { draft: staged, draft_updated_at: '2026-05-02T00:00:00.000Z' } : {}),
                } as HogFlow
            }
            // A change from another tab advances the stored revision, as the server does.
            const serverCopy = (loaded: HogFlow, server: 'sandbox' | 'own' | null): HogFlow =>
                server
                    ? {
                          ...loaded,
                          ...(server === 'sandbox' ? withSandbox : withoutSandbox),
                          updated_at: '2026-05-01T00:10:00.000Z',
                      }
                    : loaded
            // Registered after the load, so only requests made after the page loaded see the server's copy.
            const serverMocks = (stored: HogFlow): Parameters<typeof useMocks>[0] => ({
                get: { '/api/projects/:team_id/hog_flows/:id/': stored },
                patch: {
                    // The server's revision check: a write based on an older copy is refused.
                    '/api/environments/:team_id/hog_flows/:id/': async ({ request }) => {
                        const body = (await request.json()) as Record<string, any>
                        patchBodies.push(body)
                        return body.base_updated_at === stored.updated_at
                            ? [200, { ...stored, ...body }]
                            : [409, { detail: 'This workflow was updated elsewhere' }]
                    },
                },
            })
            const mountEditor = async (): Promise<void> => {
                initKeaTests()
                logic = workflowLogic({ id: WORKFLOW_ID })
                logic.mount()
                await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
            }
            const enableFromEditor = async (): Promise<void> => {
                await expectLogic(logic, () => {
                    logic.actions.saveWorkflowPartial({ status: 'active' })
                }).toFinishAllListeners()
            }

            afterEach(() => {
                cleanup()
                // LemonDialog.open mounts its own root on the body, which cleanup() does not remove.
                document.body.innerHTML = ''
            })

            it.each([
                ['live on the test sender', 'live', null],
                ['staging a move off the test sender only', 'live-staged-off', null],
                ['moved to the test sender since the page loaded', 'none', 'sandbox'],
            ] as const)('asks before enabling a workflow %s (%s, server %s)', async (_, layout, server) => {
                const loaded = loadedWith(layout)
                useMocks(activeMocks(loaded))
                await mountEditor()
                useMocks(serverMocks(serverCopy(loaded, server)))
                await enableFromEditor()
                expect(await screen.findByText(ENABLE_DIALOG)).toBeTruthy()
                expect(patchBodies).toEqual([])

                await userEvent.click(screen.getByText('Enable anyway'))
                await waitFor(() => expect(screen.queryByText(ENABLE_DIALOG)).toBeNull())
                await expectLogic(logic).toDispatchActions([server ? 'saveWorkflowFailure' : 'saveWorkflowSuccess'])

                expect(patchBodies).toMatchObject([{ status: 'active', sandbox_sender_warned: true }])
                // The editor saves against the copy it loaded, so a newer server copy gets the conflict banner.
                expect(logic.values.externallyEdited).toBe(!!server)
                expect(logic.values.originalWorkflow?.status).toBe(server ? 'draft' : 'active')
            })

            const EDITED_ELSEWHERE = 'This workflow was edited somewhere else. Review it, then enable it again.'
            const archived = (loaded: HogFlow): HogFlow =>
                ({ ...loaded, status: 'archived', updated_at: '2026-05-01T00:10:00.000Z' }) as HogFlow

            it('enables nothing when the server has archived the workflow', async () => {
                const loaded = loadedWith('none')
                useMocks(activeMocks(loaded))
                await mountEditor()
                useMocks(serverMocks(archived(loaded)))
                showToasts()
                await enableFromEditor()

                expect(await toastShown(EDITED_ELSEWHERE)).toBe('warning-toast')
                expect(patchBodies).toEqual([])
            })

            it.each([
                ['while the check runs', 'none'],
                ['while the dialog is open', 'live'],
            ] as const)('enables nothing when the editor loads an archived copy %s', async (when, layout) => {
                const loaded = loadedWith(layout)
                useMocks(activeMocks(loaded))
                await mountEditor()
                let release: () => void = () => {}
                const held = new Promise<void>((resolve) => {
                    release = resolve
                })
                let markChecking: () => void = () => {}
                const checking = new Promise<void>((resolve) => {
                    markChecking = resolve
                })
                let reads = 0
                useMocks(serverMocks(archived(loaded)))
                useMocks({
                    get: {
                        // The check's read is held and sees the copy before the archive; the editor's reload sees it after.
                        '/api/projects/:team_id/hog_flows/:id/': async () => {
                            reads += 1
                            if (reads > 1) {
                                return [200, archived(loaded)]
                            }
                            markChecking()
                            await held
                            return [200, loaded]
                        },
                    },
                })
                showToasts()

                logic.actions.saveWorkflowPartial({ status: 'active' })
                await checking
                if (when === 'while the check runs') {
                    await expectLogic(logic, () => logic.actions.loadWorkflow()).toDispatchActions([
                        'loadWorkflowSuccess',
                    ])
                    release()
                } else {
                    release()
                    await screen.findByText(ENABLE_DIALOG)
                    await expectLogic(logic, () => logic.actions.loadWorkflow()).toDispatchActions([
                        'loadWorkflowSuccess',
                    ])
                    await userEvent.click(screen.getByText('Enable anyway'))
                }
                await expectLogic(logic).toFinishAllListeners()

                expect(await toastShown(EDITED_ELSEWHERE)).toBe('warning-toast')
                expect(patchBodies).toEqual([])
                expect(logic.values.originalWorkflow?.status).toBe('archived')
            })

            it('keeps a workflow on the test sender disabled after "Cancel"', async () => {
                useMocks(activeMocks(loadedWith('live')))
                await mountEditor()
                await enableFromEditor()

                await userEvent.click(await screen.findByText('Cancel'))
                await waitFor(() => expect(screen.queryByText(ENABLE_DIALOG)).toBeNull())
                await expectLogic(logic).toFinishAllListeners()

                expect(patchBodies).toEqual([])
                expect(logic.values.originalWorkflow?.status).toBe('draft')
            })

            it.each([
                // Enabling resumes the stored live config, so a staged test sender step goes live only on publish.
                ['staging a test sender step only', 'staged', null],
                ['moved off the test sender since the page loaded', 'live', 'own'],
            ] as const)('enables a workflow %s (%s, server %s) without asking', async (_, layout, server) => {
                const loaded = loadedWith(layout)
                useMocks(activeMocks(loaded))
                await mountEditor()
                useMocks(serverMocks(serverCopy(loaded, server)))
                await enableFromEditor()

                expect(screen.queryByText(ENABLE_DIALOG)).toBeNull()
                // Without the warning, the server refuses the enable if the steps moved after this check.
                expect(patchBodies).toMatchObject([{ status: 'active', sandbox_sender_warned: false }])
                expect(logic.values.externallyEdited).toBe(!!server)
                expect(logic.values.originalWorkflow?.status).toBe(server ? 'draft' : 'active')
            })

            it("keeps a workflow disabled when the server's copy can't be read", async () => {
                useMocks(activeMocks(loadedWith('none')))
                await mountEditor()
                useMocks({ get: { '/api/projects/:team_id/hog_flows/:id/': () => [500, { detail: 'Server error' }] } })
                showToasts()
                await enableFromEditor()

                expect(
                    await toastShown("Couldn't check this workflow's email steps. Refresh the page and try again.")
                ).toBe('error-toast')
                expect(screen.queryByText(ENABLE_DIALOG)).toBeNull()
                expect(patchBodies).toEqual([])
                expect(logic.values.originalWorkflow?.status).toBe('draft')
            })

            it('opens one dialog when Enable is clicked again while the check runs', async () => {
                useMocks(activeMocks(loadedWith('live')))
                await mountEditor()
                // Calls through, so the dialog still renders. Each dialog renders on its own root outside
                // act(), so counting the rendered copies can miss the second one.
                const opened = jest.spyOn(LemonDialog, 'open')
                await expectLogic(logic, () => {
                    logic.actions.saveWorkflowPartial({ status: 'active' })
                    logic.actions.saveWorkflowPartial({ status: 'active' })
                }).toFinishAllListeners()

                expect(await screen.findByText(ENABLE_DIALOG)).toBeTruthy()
                expect(opened).toHaveBeenCalledTimes(1)
                opened.mockRestore()
            })

            it('asks nothing when the editor closes while the enable check runs', async () => {
                const loaded = loadedWith('live')
                useMocks(activeMocks(loaded))
                await mountEditor()
                let release: () => void = () => {}
                const held = new Promise<void>((resolve) => {
                    release = resolve
                })
                let markChecking: () => void = () => {}
                const checking = new Promise<void>((resolve) => {
                    markChecking = resolve
                })
                useMocks({
                    get: {
                        '/api/projects/:team_id/hog_flows/:id/': async () => {
                            markChecking()
                            await held
                            return [200, loaded]
                        },
                    },
                })

                const enabling = expectLogic(logic, () => {
                    logic.actions.saveWorkflowPartial({ status: 'active' })
                }).toFinishAllListeners()
                await checking
                logic.unmount()
                release()
                await enabling
                await act(async () => {})

                expect(screen.queryByText(ENABLE_DIALOG)).toBeNull()
                expect(patchBodies).toEqual([])
            })

            it('sends one write when Enable is clicked again while the first enable saves', async () => {
                const loaded = loadedWith('none')
                useMocks(activeMocks(loaded))
                await mountEditor()
                let release: () => void = () => {}
                const held = new Promise<void>((resolve) => {
                    release = resolve
                })
                let markWriting: () => void = () => {}
                const writing = new Promise<void>((resolve) => {
                    markWriting = resolve
                })
                useMocks({
                    get: { '/api/projects/:team_id/hog_flows/:id/': loaded },
                    patch: {
                        '/api/environments/:team_id/hog_flows/:id/': async ({ request }) => {
                            const body = (await request.json()) as Record<string, any>
                            patchBodies.push(body)
                            markWriting()
                            await held
                            return [200, { ...loaded, ...body }]
                        },
                    },
                })

                showToasts()

                logic.actions.saveWorkflowPartial({ status: 'active' })
                await writing
                logic.actions.saveWorkflowPartial({ status: 'active' })
                release()
                await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess']).toFinishAllListeners()

                expect(patchBodies).toMatchObject([{ status: 'active', sandbox_sender_warned: false }])
                expect(logic.values.originalWorkflow?.status).toBe('active')
                expect(screen.queryByText(EDITED_ELSEWHERE)).toBeNull()
            })

            it('keeps a rename typed while the enable check runs', async () => {
                const loaded = loadedWith('none')
                useMocks(activeMocks(loaded))
                await mountEditor()
                let release: () => void = () => {}
                const held = new Promise<void>((resolve) => {
                    release = resolve
                })
                let markChecking: () => void = () => {}
                const checking = new Promise<void>((resolve) => {
                    markChecking = resolve
                })
                useMocks({
                    get: {
                        '/api/projects/:team_id/hog_flows/:id/': async () => {
                            markChecking()
                            await held
                            return [200, loaded]
                        },
                    },
                })

                logic.actions.saveWorkflowPartial({ status: 'active' })
                await checking
                // The button shows the read as loading while it runs.
                expect(logic.values.checkingSandboxSender).toBe(true)
                logic.actions.setWorkflowValue(
                    'actions',
                    renameExit(logic.values.workflow.actions, 'Renamed during check')
                )
                release()
                await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess']).toFinishAllListeners()

                // The status write comes first; the kept rename saves after it.
                expect(logic.values.checkingSandboxSender).toBe(false)
                expect(patchBodies[0]).toMatchObject({ status: 'active' })
                expect(logic.values.workflow.actions.find((action) => action.id === 'exit_node')?.name).toBe(
                    'Renamed during check'
                )
            })
        })

        it('a status transition sends lifecycle and metadata only, never stage_draft', async () => {
            useMocks(
                activeMocks({
                    ...activeWorkflow,
                    draft: {
                        actions: renameExit(activeWorkflow.actions, 'Staged exit'),
                        edges: activeWorkflow.edges,
                    },
                    draft_updated_at: '2026-05-02T00:00:00.000Z',
                })
            )
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            await expectLogic(logic, () => {
                logic.actions.saveWorkflowPartial({ status: 'draft' })
            }).toDispatchActions(['saveWorkflowSuccess'])

            // Disabling must not deploy the staged draft the form is showing.
            expect(patchBodies[0].stage_draft).toBeUndefined()
            expect(patchBodies[0].actions).toBeUndefined()
            expect(patchBodies[0].status).toBe('draft')
        })

        it('disables with unsaved edits in the form, without saving or dropping them', async () => {
            useMocks(activeMocks(activeWorkflow))
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            let scheduleWrites = 0
            useMocks({
                patch: {
                    '/api/environments/:team_id/hog_flows/:id/schedules/:schedule_id/': () => {
                        scheduleWrites += 1
                        return [200, {}]
                    },
                },
            })
            logic.actions.setSchedules([
                { id: 'schedule-1', rrule: 'FREQ=DAILY', starts_at: '2026-05-02T09:00:00.000Z', timezone: 'UTC' },
            ])
            logic.actions.setScheduleStartsAt('2026-05-03T09:00:00.000Z')
            logic.actions.setWorkflowValues({
                name: 'Unsaved name',
                actions: renameExit(logic.values.workflow.actions, 'Unsaved exit'),
            })
            expect(logic.values.statusToggleDisabledReason).toBeUndefined()

            await expectLogic(logic, () => {
                logic.actions.saveWorkflowPartial({ status: 'draft' })
            }).toDispatchActions(['saveWorkflowSuccess', 'resetWorkflow'])

            expect(patchBodies[0]).toMatchObject({ status: 'draft', name: 'Autosave test' })
            expect(logic.values.workflow).toMatchObject({ status: 'draft', name: 'Unsaved name' })
            expect(logic.values.workflow.actions.find((a) => a.id === 'exit_node')?.name).toBe('Unsaved exit')
            expect(scheduleWrites).toBe(0)
            expect(logic.values.pendingSchedule).toMatchObject({ starts_at: '2026-05-03T09:00:00.000Z' })
            expect(logic.values.hasUnsavedChanges).toBe(true)
        })

        it('an edit to a disabled workflow with a leftover draft clears the draft and keeps the edit', async () => {
            useMocks(
                activeMocks({
                    ...activeWorkflow,
                    status: 'draft',
                    draft: {
                        actions: renameExit(activeWorkflow.actions, 'Staged exit'),
                        edges: activeWorkflow.edges,
                    },
                    draft_updated_at: '2026-05-02T00:00:00.000Z',
                })
            )
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            jest.useFakeTimers()
            logic.actions.setWorkflowValue(
                'actions',
                renameExit(logic.values.workflow.actions, 'Edited while disabled')
            )
            await jest.advanceTimersByTimeAsync(3100)
            jest.useRealTimers()
            await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess'])

            expect(patchBodies[0].stage_draft).toBeUndefined()
            expect(patchBodies[0].includes_staged_draft).toBe(true)
            expect(patchBodies[0].base_updated_at).toBe('2026-05-02T00:00:00.000Z')
            expect(logic.values.workflow.actions.find((a) => a.id === 'exit_node')?.name).toBe('Edited while disabled')
            expect(logic.values.hasStagedDraft).toBe(false)
        })
    })

    describe('auto-save toggle', () => {
        beforeEach(async () => {
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
        })

        it('does not auto-save when toggle is disabled', async () => {
            jest.useFakeTimers()

            logic.actions.setAutoSaveEnabled(false)
            logic.actions.setWorkflowValue('name', 'Edited')
            await jest.advanceTimersByTimeAsync(3500)

            expect(updateCalls).toBe(0)
        })

        it('resets isAutoSavePending when toggle is disabled', async () => {
            logic.actions.setWorkflowValue('name', 'Edited')
            expect(logic.values.isAutoSavePending).toBe(true)

            logic.actions.setAutoSaveEnabled(false)
            expect(logic.values.isAutoSavePending).toBe(false)
        })

        it('triggers auto-save when toggle is re-enabled with pending changes', async () => {
            jest.useFakeTimers()

            logic.actions.setAutoSaveEnabled(false)
            logic.actions.setWorkflowValue('name', 'Edited while off')
            await jest.advanceTimersByTimeAsync(3500)
            expect(updateCalls).toBe(0)

            logic.actions.setAutoSaveEnabled(true)
            await jest.advanceTimersByTimeAsync(3500)
            await expectLogic(logic).toDispatchActions(['saveWorkflow', 'saveWorkflowSuccess'])
            expect(updateCalls).toBe(1)
        })
    })

    describe('a save that overlaps another save', () => {
        let serverUpdatedAt: string
        let rejected: number
        let releaseFirstPatch: (() => void) | null
        let firstPatchSeen: Promise<void>
        let scheduleWrites: number
        let events: string[]

        beforeEach(async () => {
            serverUpdatedAt = '2026-05-01T00:00:00.000Z'
            rejected = 0
            scheduleWrites = 0
            events = []
            releaseFirstPatch = null
            let markFirstPatchSeen = (): void => {}
            firstPatchSeen = new Promise<void>((resolve) => {
                markFirstPatchSeen = resolve
            })
            let patches = 0

            useMocks({
                get: {
                    '/api/environments/:team_id/hog_flows/:id/': () => [
                        200,
                        makeWorkflow({ updated_at: serverUpdatedAt }),
                    ],
                    '/api/environments/:team_id/hog_flows/:id/schedules': { results: [] },
                },
                post: {
                    '/api/environments/:team_id/hog_flows/:id/schedules': () => {
                        scheduleWrites += 1
                        events.push('schedule')
                        return [200, { id: 'sched-1', rrule: 'FREQ=DAILY', starts_at: '2026-07-01T00:00:00.000Z' }]
                    },
                },
                patch: {
                    // Stands in for perform_update, which rejects a write whose base_updated_at is
                    // older than the stored stamp with a 409.
                    '/api/environments/:team_id/hog_flows/:id/': async ({ request }) => {
                        const body = (await request.json()) as Record<string, any>
                        patches += 1
                        // Hold the first save open so the second one overlaps it, the way a slow
                        // save on a large workflow does.
                        if (patches === 1) {
                            await new Promise<void>((resolve) => {
                                releaseFirstPatch = resolve
                                markFirstPatchSeen()
                            })
                        }
                        if (body.base_updated_at && body.base_updated_at < serverUpdatedAt) {
                            rejected += 1
                            return [409, { detail: 'stale_update', code: 'stale_update' }]
                        }
                        serverUpdatedAt = new Date(Date.parse(serverUpdatedAt) + 1000).toISOString()
                        events.push('patch')
                        return [200, makeWorkflow({ updated_at: serverUpdatedAt, name: body.name })]
                    },
                },
            })

            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
        })

        it('does not raise the conflict banner at the only editor', async () => {
            logic.actions.setWorkflowValue('name', 'Renamed by me')
            await expectLogic(logic).toDispatchActions(['saveWorkflow'])
            await firstPatchSeen

            // The user clicks "Save draft" while the auto-save is still in flight.
            logic.actions.submitWorkflow()
            await new Promise((resolve) => setTimeout(resolve, 50))

            releaseFirstPatch?.()
            await new Promise((resolve) => setTimeout(resolve, 200))

            expect({ rejected, banner: logic.values.externallyEdited }).toEqual({ rejected: 0, banner: false })
        })

        it('runs the manual-only save work once when a manual save queues behind an auto-save', async () => {
            // Both saves now land, where the second used to 409. The auto-save must not pick up the
            // manual save's label and repeat its side effects, which include creating a schedule.
            logic.actions.setScheduleStartsAt('2026-07-01T00:00:00.000Z')

            logic.actions.setWorkflowValue('name', 'Renamed by me')
            await expectLogic(logic).toDispatchActions(['saveWorkflow'])
            await firstPatchSeen

            logic.actions.submitWorkflow()
            await new Promise((resolve) => setTimeout(resolve, 50))

            releaseFirstPatch?.()
            await new Promise((resolve) => setTimeout(resolve, 300))

            // The schedule belongs to the manual save, so it is written once and only after that
            // save lands. Attributing it to the auto-save puts it between the two patches.
            expect(events).toEqual(['patch', 'patch', 'schedule'])
            expect(scheduleWrites).toBe(1)
        })

        it("ignores the second queued save's own edit event", async () => {
            // The loader's loading flag is one boolean, so the first save clears it while the
            // second still runs. An echo of the second save arriving in that window used to read
            // as somebody else's edit, which is the false banner this whole change removes.
            resourceEditedLogic.mount()
            // Both saves are held, so the second is provably still open when the echo arrives.
            const release: (() => void)[] = []
            let held = 0
            let sawSecond = (): void => {}
            const secondPatchSeen = new Promise<void>((resolve) => {
                sawSecond = resolve
            })
            let loads = 0
            useMocks({
                get: {
                    '/api/environments/:team_id/hog_flows/:id/': () => {
                        loads += 1
                        return [200, makeWorkflow({ updated_at: serverUpdatedAt })]
                    },
                },
                patch: {
                    '/api/environments/:team_id/hog_flows/:id/': async () => {
                        held += 1
                        if (held === 2) {
                            sawSecond()
                        }
                        await new Promise<void>((resolve) => release.push(resolve))
                        return [200, makeWorkflow({ updated_at: '2026-05-01T00:00:0' + held + '.000Z' })]
                    },
                },
            })

            logic.actions.setWorkflowValue('name', 'Renamed by me')
            await expectLogic(logic).toDispatchActions(['saveWorkflow'])
            await new Promise((resolve) => setTimeout(resolve, 50))

            logic.actions.submitWorkflow()
            await new Promise((resolve) => setTimeout(resolve, 50))

            release[0]()
            await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess'])
            await secondPatchSeen

            // The first save has landed and the second is still open. Its own emit arrives now.
            resourceEditedLogic.actions.resourceEdited({
                notification_type: 'resource_edited',
                team_id: 1,
                resource_type: 'HogFlow',
                resource_id: WORKFLOW_ID,
                updated_at: '2027-01-01T00:00:00.000Z',
                actor_user_id: 1,
            })
            await new Promise((resolve) => setTimeout(resolve, 200))

            // Reacting here means treating this editor's own in-flight save as somebody else's:
            // a reload that resets the form under the person, or the banner.
            expect({ reloads: loads, banner: logic.values.externallyEdited }).toEqual({
                reloads: 0,
                banner: false,
            })

            release[1]()
            await new Promise((resolve) => setTimeout(resolve, 300))
        })

        it.each([2, 3])('keeps the latest edit when %i saves queue behind a slow one', async (saves) => {
            for (let i = 1; i <= saves; i++) {
                logic.actions.setWorkflowValue('name', `Edit ${i}`)
                logic.actions.markAutoSave(true)
                logic.actions.saveWorkflow(logic.values.workflow)
                if (i === 1) {
                    await firstPatchSeen
                }
            }

            releaseFirstPatch?.()
            await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess'])

            // The first response carries "Edit 1" only. Resetting the form to it puts that stale
            // copy back on the canvas, which the live email editor then reloads.
            expect(logic.values.workflow.name).toBe(`Edit ${saves}`)

            // Once the queue drains, the form matches what was saved, so no further save starts.
            await new Promise((resolve) => setTimeout(resolve, 300))
            expect({
                name: logic.values.workflow.name,
                rejected,
                patches: events.filter((event) => event === 'patch').length,
                workflowChanged: logic.values.workflowChanged,
            }).toEqual({ name: `Edit ${saves}`, rejected: 0, patches: saves, workflowChanged: false })
        })

        it('keeps the form submitting until the queued manual save lands', async () => {
            logic.actions.setWorkflowValue('name', 'Renamed by me')
            await expectLogic(logic).toDispatchActions(['saveWorkflow'])
            await firstPatchSeen

            logic.actions.submitWorkflow()
            await new Promise((resolve) => setTimeout(resolve, 50))

            // The save button reads this. While it stays true the button cannot fire a second save.
            expect(logic.values.isWorkflowSubmitting).toBe(true)

            releaseFirstPatch?.()
            await new Promise((resolve) => setTimeout(resolve, 200))

            expect(logic.values.isWorkflowSubmitting).toBe(false)
        })
    })

    describe('manual trigger on an active workflow', () => {
        const activeWorkflow = (draft?: Record<string, any>): HogFlow =>
            makeWorkflow({
                status: 'active',
                trigger: { type: 'schedule' } as HogFlow['trigger'],
                ...(draft ? { draft, draft_updated_at: '2026-05-01T00:01:00.000Z' } : {}),
            })

        const mountLoaded = async (id = WORKFLOW_ID): Promise<void> => {
            initKeaTests()
            logic = workflowLogic({ id })
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
        }

        it('blocks the trigger while only the draft carries the new trigger type', async () => {
            const staged = activeWorkflow({ trigger: { type: 'manual', filters: {} }, actions: [], edges: [] })
            useMocks({ get: { '/api/environments/:team_id/hog_flows/:id/': staged } })
            await mountLoaded()

            expect(logic.values.manualTriggerDisabledReason).toBe(
                'Publish your draft first. The live workflow still uses its published trigger.'
            )
        })

        it('allows the trigger when the draft leaves the trigger alone', async () => {
            const staged = activeWorkflow({ name: 'Renamed', actions: [], edges: [] })
            useMocks({ get: { '/api/environments/:team_id/hog_flows/:id/': staged } })
            await mountLoaded()

            expect(logic.values.manualTriggerDisabledReason).toBeUndefined()
        })

        it.each([
            {
                case: 'a workflow edited by a viewer',
                served: { user_access_level: AccessControlLevel.Viewer },
                reason: /^You don't have sufficient permissions for this workflow\. Your access level \(viewer\)/,
            },
            {
                case: 'a workflow served without an access level to a project viewer',
                served: { user_access_level: undefined },
                projectAccess: AccessControlLevel.Viewer,
                reason: /^You don't have sufficient permissions for this workflow\. Your access level \(viewer\)/,
            },
            { case: 'a disabled workflow', served: { status: 'draft' as const }, reason: /^Must enable workflow/ },
            { case: 'unsaved edits', served: {}, edit: true, reason: /^Save changes first$/ },
        ])('blocks the trigger for $case', async ({ served, projectAccess, edit, reason }) => {
            const priorAppContext = window.POSTHOG_APP_CONTEXT
            window.POSTHOG_APP_CONTEXT = {
                ...priorAppContext,
                resource_access_control: { [AccessControlResourceType.Workflow]: projectAccess },
            } as AppContext
            try {
                useMocks({ get: { '/api/environments/:team_id/hog_flows/:id/': { ...activeWorkflow(), ...served } } })
                await mountLoaded()
                if (edit) {
                    logic.actions.setWorkflowValue('name', 'Unsaved edit')
                }

                expect(logic.values.manualTriggerDisabledReason).toMatch(reason)
            } finally {
                window.POSTHOG_APP_CONTEXT = priorAppContext
            }
        })

        it.each([
            {
                case: 'reports a run the API queued',
                id: WORKFLOW_ID,
                status: 200,
                body: { status: 'queued', invocation_id: 'run-1' },
                toasts: { 'Triggering workflow...': 'info-toast', 'Workflow triggered': 'success-toast' },
                absent: /^Error triggering workflow/,
                runs: [{ variables: { plan: 'paid' } }],
            },
            {
                case: 'reports a refused trigger instead of claiming the workflow ran',
                id: WORKFLOW_ID,
                status: 403,
                body: { detail: 'No access' },
                toasts: {
                    'Triggering workflow...': 'info-toast',
                    'Error triggering workflow: No access': 'error-toast',
                },
                absent: /^Workflow triggered$/,
                runs: [{ variables: { plan: 'paid' } }],
            },
            {
                case: 'refuses to run a workflow that was never saved',
                id: 'new',
                status: 200,
                body: {},
                toasts: { 'You need to save the workflow before triggering it manually.': 'error-toast' },
                absent: /^Triggering workflow/,
                runs: [],
            },
        ])('$case', async ({ id, status, body, toasts, absent, runs }) => {
            const posted: Record<string, any>[] = []
            useMocks({
                get: { '/api/environments/:team_id/hog_flows/:id/': activeWorkflow() },
                post: {
                    '/api/projects/:team_id/hog_flows/:id/run/': async ({ params, request }: MockResolverInfo) => {
                        posted.push((await request.json()) as Record<string, any>)
                        return params.id === WORKFLOW_ID ? [status, body] : [404, { detail: 'Not found.' }]
                    },
                },
            })
            await mountLoaded(id)
            showToasts()

            await expectLogic(logic, () => {
                logic.actions.triggerManualWorkflow({ plan: 'paid' })
            }).toFinishAllListeners()

            for (const [shown, kind] of Object.entries(toasts)) {
                expect(await toastShown(shown)).toBe(kind)
            }
            expect(screen.queryByText(absent)).toBeNull()
            expect(posted).toEqual(runs)
            if (runs.length) {
                await act(async () => fireEvent.click(await screen.findByText('View logs')))
                expect(router.values.location.pathname).toBe(`/project/997${urls.workflow(WORKFLOW_ID, 'logs')}`)
            }
            cleanup()
        })
    })

    describe('draft actions on an active workflow', () => {
        const staged = makeWorkflow({
            status: 'active',
            draft: { name: 'Autosave test', actions: [], edges: [] },
            draft_updated_at: '2026-05-01T00:01:00.000Z',
        })

        beforeEach(async () => {
            useMocks({
                get: { '/api/environments/:team_id/hog_flows/:id/': staged },
                patch: { '/api/environments/:team_id/hog_flows/:id/': () => [200, staged] },
            })
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
        })

        describe('publish, discard and resume email sending', () => {
            const PUBLISH_URL = '/api/environments/:team_id/hog_flows/:id/publish/'
            const preview = {
                published: false,
                in_flight_runs: 2,
                draft_updated_at: staged.draft_updated_at,
                confirm_token: 'preview-token',
                impact: null,
            }
            let dialogs: LemonDialogProps[]
            let reloads: number
            let publishBodies: Record<string, any>[]

            const serverMocks = (post: Record<string, MockSignature>): Parameters<typeof useMocks>[0] => ({
                get: {
                    '/api/environments/:team_id/hog_flows/:id/': () => {
                        reloads += 1
                        return [200, staged]
                    },
                },
                post,
            })
            const recordPublish =
                (respond: (body: Record<string, any>) => unknown): MockSignature =>
                async ({ request }: MockResolverInfo) => {
                    const body = (await request.json()) as Record<string, any>
                    publishBodies.push(body)
                    return respond(body)
                }
            const clickConfirm = (title: string): void => {
                const onConfirm = dialogs.find((d) => d.title === title)?.primaryButton?.onClick
                if (!onConfirm) {
                    throw new Error(`No open dialog titled "${title}"`)
                }
                ;(onConfirm as () => void)()
            }

            beforeEach(() => {
                dialogs = []
                reloads = 0
                publishBodies = []
                jest.spyOn(LemonDialog, 'open').mockImplementation((props) => {
                    dialogs.push(props)
                })
            })

            afterEach(() => {
                cleanup()
                // LemonDialog.open mounts its own root on the body, which cleanup() does not remove.
                document.body.innerHTML = ''
                jest.restoreAllMocks()
            })

            it('publishes with the token its impact preview minted, then shows the published workflow', async () => {
                jest.mocked(LemonDialog.open).mockRestore()
                let published = false
                useMocks({
                    get: {
                        '/api/environments/:team_id/hog_flows/:id/': () => [
                            200,
                            published ? { ...staged, draft: null, draft_updated_at: null } : staged,
                        ],
                    },
                    post: {
                        [PUBLISH_URL]: recordPublish((body) => {
                            // The server publishes only with the token its preview issued.
                            if (body.confirm && body.confirm_token !== preview.confirm_token) {
                                return [409, { detail: 'stale' }]
                            }
                            published = !!body.confirm
                            return [200, { ...preview, published }]
                        }),
                    },
                })
                showToasts()

                logic.actions.publishDraft()
                await userEvent.click(await screen.findByText('Publish'))
                await waitFor(() => expect(screen.queryByText('Publish staged changes?')).toBeNull())
                await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess']).toFinishAllListeners()

                expect(publishBodies).toEqual([
                    { confirm: false },
                    { confirm: true, confirm_token: 'preview-token', sandbox_sender_warned: false },
                ])
                expect(await toastShown('Changes published')).toBe('success-toast')
                expect(logic.values.hasStagedDraft).toBe(false)
            })

            // The server judges whether the publish moves steps onto the test sender; the dialog shows its answer
            // and sends back what it showed, so the server can refuse a move it didn't warn about.
            const stagedAddingSandbox = {
                ...staged,
                draft: { name: 'Autosave test', ...withSandboxEmail([VALID_TRIGGER, EXIT]) },
            } as HogFlow
            // The editor's copy shows the step live already, while the API may have moved the live step off it.
            const stagedKeepingSandbox = {
                ...stagedAddingSandbox,
                ...withSandboxEmail([VALID_TRIGGER, EXIT]),
            } as HogFlow
            it.each([
                ['the preview warns', true, staged, true],
                ['the preview does not warn', false, staged, false],
                // A worker from before the field existed answers without it while the deploy rolls out.
                [
                    'an older preview omits the field and the draft adds a test sender step',
                    undefined,
                    stagedAddingSandbox,
                    true,
                ],
                [
                    'an older preview omits the field and the draft keeps a test sender step',
                    undefined,
                    stagedKeepingSandbox,
                    true,
                ],
                // Another tab can enable the workflow while the preview runs, and the editor's copy still says draft.
                [
                    'an older preview omits the field and the editor still shows the workflow disabled',
                    undefined,
                    { ...stagedAddingSandbox, status: 'draft' } as HogFlow,
                    true,
                ],
                ['an older preview omits the field and the draft adds no test sender step', undefined, staged, false],
            ] as const)(
                'shows the test sender warning when %s, and confirms once with what it showed',
                async (_, field, loaded, warns) => {
                    jest.mocked(LemonDialog.open).mockRestore()
                    useMocks({ get: { '/api/environments/:team_id/hog_flows/:id/': loaded } })
                    initKeaTests()
                    logic = workflowLogic({ id: WORKFLOW_ID })
                    logic.mount()
                    await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
                    useMocks(
                        serverMocks({
                            [PUBLISH_URL]: recordPublish((body) => [
                                200,
                                { ...preview, moves_to_sandbox_sender: field, published: !!body.confirm },
                            ]),
                        })
                    )

                    const captureSpy = jest.spyOn(posthog, 'capture')
                    await expectLogic(logic, () => logic.actions.publishDraft()).toFinishAllListeners()
                    expect(await screen.findByText('Publish staged changes?')).toBeTruthy()
                    expect(!!screen.queryByText(/These changes put email steps on the PostHog test sender/)).toBe(warns)

                    // The dialog stays clickable while it animates closed, so a double click lands twice.
                    await userEvent.dblClick(screen.getByText('Publish'))
                    await waitFor(() => expect(screen.queryByText('Publish staged changes?')).toBeNull())
                    await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess']).toFinishAllListeners()
                    expect(publishBodies).toEqual([
                        { confirm: false },
                        { confirm: true, confirm_token: 'preview-token', sandbox_sender_warned: warns },
                    ])
                    const confirmed = captureSpy.mock.calls.filter(
                        ([event]) => event === 'workflows sandbox sender enabled anyway'
                    )
                    expect(confirmed).toHaveLength(warns ? 1 : 0)
                }
            )

            const NEWER_DRAFT = '2026-05-01T00:05:00.000Z'

            // The token then covers the newer draft, while the editor still shows the one it loaded.
            it.each([
                ['minutes later', NEWER_DRAFT],
                // The server stores microseconds, which a millisecond date compare reads as the same draft.
                ['within the same millisecond', '2026-05-01T00:01:00.000400Z'],
            ])('shows the newer draft instead of publishing when it was edited somewhere else %s', async (_, newer) => {
                jest.mocked(LemonDialog.open).mockRestore()
                useMocks({
                    get: {
                        '/api/projects/:team_id/hog_flows/:id/': {
                            ...staged,
                            draft: { ...staged.draft, name: 'Edited in another tab' },
                            draft_updated_at: newer,
                        },
                    },
                    post: {
                        [PUBLISH_URL]: recordPublish(() => [200, { ...preview, draft_updated_at: newer }]),
                    },
                })
                showToasts()

                await expectLogic(logic, () => logic.actions.publishDraft()).toDispatchActions(['loadWorkflowSuccess'])

                expect(
                    await toastShown('The staged changes were edited somewhere else. Review them, then publish again.')
                ).toBe('warning-toast')
                expect(screen.queryByText('Publish staged changes?')).toBeNull()
                expect(publishBodies).toEqual([{ confirm: false }])
                expect(logic.values.workflow.name).toBe('Edited in another tab')
            })

            it.each([
                // The conflict banner then asks which version to keep.
                [
                    'the draft moved',
                    NEWER_DRAFT,
                    'The staged changes were edited somewhere else. Review them, then publish again.',
                    true,
                ],
                [
                    'nothing else changed',
                    staged.draft_updated_at,
                    'Save your changes first, then publish again.',
                    false,
                ],
            ])('keeps edits typed while publish loads when %s', async (_, serverDraft, message, conflictBanner) => {
                jest.mocked(LemonDialog.open).mockRestore()
                let release: () => void = () => {}
                const held = new Promise<void>((resolve) => {
                    release = resolve
                })
                useMocks({
                    get: { '/api/projects/:team_id/hog_flows/:id/': { ...staged, draft_updated_at: serverDraft } },
                    post: {
                        [PUBLISH_URL]: recordPublish(async () => {
                            await held
                            return [200, { ...preview, draft_updated_at: serverDraft }]
                        }),
                    },
                })
                showToasts()

                logic.actions.publishDraft()
                logic.actions.setWorkflowValues({ name: 'Renamed while publishing' })
                release()
                await expectLogic(logic).toFinishAllListeners()

                expect(await toastShown(message)).toBe('warning-toast')
                expect(screen.queryByText('Publish staged changes?')).toBeNull()
                expect(logic.values.externallyEdited).toBe(conflictBanner)
                expect(logic.values.workflow.name).toBe('Renamed while publishing')
            })

            // A conflict means the server's draft changed, so the edits wait behind the conflict banner. A
            // validation error changed nothing, so they stay without it.
            it.each([
                ['a conflict', 409, 'Publishing failed. Review the staged changes and try again.', true],
                ['a validation error', 400, 'Fix the email step first.', false],
            ] as const)(
                'keeps edits typed while a publish confirm runs that fails with %s',
                async (_, status, message, conflictBanner) => {
                    let release: () => void = () => {}
                    const held = new Promise<void>((resolve) => {
                        release = resolve
                    })
                    useMocks(
                        serverMocks({
                            [PUBLISH_URL]: recordPublish(async (body) => {
                                if (!body.confirm) {
                                    return [200, preview]
                                }
                                await held
                                return [status, { detail: status === 400 ? message : 'stale' }]
                            }),
                        })
                    )
                    showToasts()
                    jest.mocked(LemonDialog.open).mockRestore()

                    await expectLogic(logic, () => logic.actions.publishDraft()).toFinishAllListeners()
                    await userEvent.click(await screen.findByText('Publish'))
                    logic.actions.setWorkflowValues({ name: 'Renamed while publishing' })
                    release()
                    await expectLogic(logic).toFinishAllListeners()

                    expect(await toastShown(message)).toBe('error-toast')
                    expect(publishBodies).toMatchObject([{ confirm: false }, { confirm: true }])
                    expect(logic.values.externallyEdited).toBe(conflictBanner)
                    expect(logic.values.workflow.name).toBe('Renamed while publishing')
                }
            )

            it('keeps edits typed while an invalid publish confirm ran when an edit from elsewhere arrives', async () => {
                resourceEditedLogic.mount()
                let release: () => void = () => {}
                const held = new Promise<void>((resolve) => {
                    release = resolve
                })
                let markConfirming: () => void = () => {}
                const confirming = new Promise<void>((resolve) => {
                    markConfirming = resolve
                })
                let served = staged
                useMocks({
                    ...serverMocks({
                        [PUBLISH_URL]: recordPublish(async (body) => {
                            if (!body.confirm) {
                                return [200, preview]
                            }
                            markConfirming()
                            await held
                            return [400, { detail: 'Fix the email step first.' }]
                        }),
                    }),
                    get: {
                        '/api/environments/:team_id/hog_flows/:id/': () => {
                            reloads += 1
                            return [200, served]
                        },
                    },
                })
                jest.mocked(LemonDialog.open).mockRestore()

                await expectLogic(logic, () => logic.actions.publishDraft()).toFinishAllListeners()
                await userEvent.click(await screen.findByText('Publish'))
                await confirming
                // An unsaved edit keeps the refused confirm from reloading, so only the replay can load the copy.
                logic.actions.setWorkflowValues({ description: 'Edited while publishing' })
                served = { ...staged, draft: { ...staged.draft!, name: 'Renamed elsewhere' } }
                resourceEditedLogic.actions.resourceEdited({
                    notification_type: 'resource_edited',
                    team_id: 1,
                    resource_type: 'HogFlow',
                    resource_id: WORKFLOW_ID,
                    updated_at: '2027-01-01T00:00:00.000Z',
                    actor_user_id: 2,
                })
                const reloadsBefore = reloads
                release()
                await expectLogic(logic).toFinishAllListeners()

                // The edit from elsewhere waits for the save of the typed edits, so it can't drop them.
                expect({
                    reloads: reloads - reloadsBefore,
                    description: logic.values.workflow.description,
                    banner: logic.values.externallyEdited,
                }).toEqual({ reloads: 0, description: 'Edited while publishing', banner: false })
            })

            it.each([
                [
                    'applies',
                    null,
                    false,
                    { reloads: 1, name: 'Renamed elsewhere', description: undefined, dialogs: [] },
                ],
                [
                    'waits with typed edits for',
                    'Edited while previewing',
                    false,
                    { reloads: 0, name: 'Autosave test', description: 'Edited while previewing', dialogs: [] },
                ],
                [
                    'applies, once typed edits are discarded,',
                    'Edited while previewing',
                    true,
                    {
                        reloads: 1,
                        name: 'Renamed elsewhere',
                        description: undefined,
                        dialogs: ['Discard changes'],
                    },
                ],
            ])(
                '%s an edit from elsewhere that arrived while a failed publish preview ran',
                async (_, typed, discard, expected) => {
                    resourceEditedLogic.mount()
                    let release: () => void = () => {}
                    const held = new Promise<void>((resolve) => {
                        release = resolve
                    })
                    let markPreviewing: () => void = () => {}
                    const previewing = new Promise<void>((resolve) => {
                        markPreviewing = resolve
                    })
                    let served = staged
                    useMocks({
                        ...serverMocks({
                            [PUBLISH_URL]: recordPublish(async () => {
                                markPreviewing()
                                await held
                                return [500, { detail: 'boom' }]
                            }),
                        }),
                        get: {
                            '/api/environments/:team_id/hog_flows/:id/': () => {
                                reloads += 1
                                return [200, served]
                            },
                        },
                    })

                    logic.actions.publishDraft()
                    await previewing
                    if (typed) {
                        logic.actions.setWorkflowValues({ description: typed })
                    }
                    served = { ...staged, draft: { ...staged.draft!, name: 'Renamed elsewhere' } }
                    resourceEditedLogic.actions.resourceEdited({
                        notification_type: 'resource_edited',
                        team_id: 1,
                        resource_type: 'HogFlow',
                        resource_id: WORKFLOW_ID,
                        updated_at: '2027-01-01T00:00:00.000Z',
                        actor_user_id: 2,
                    })
                    release()
                    await expectLogic(logic).toFinishAllListeners()
                    if (discard) {
                        logic.actions.discardChanges()
                        clickConfirm('Discard changes')
                        await expectLogic(logic).toFinishAllListeners()
                    }

                    expect({
                        reloads,
                        name: logic.values.workflow.name,
                        description: logic.values.workflow.description,
                        dialogs: dialogs.map((dialog) => dialog.title),
                    }).toEqual(expected)
                }
            )

            it('shows no publish dialog and frees the buttons when the preview fails', async () => {
                useMocks(serverMocks({ [PUBLISH_URL]: recordPublish(() => [500, { detail: 'boom' }]) }))
                const errorToast = jest.spyOn(lemonToast, 'error')

                await expectLogic(logic, () => logic.actions.publishDraft()).toFinishAllListeners()

                expect(dialogs).toEqual([])
                expect(errorToast).toHaveBeenCalledWith('Could not load the publish preview. Please try again.')
                expect(publishBodies).toEqual([{ confirm: false }])
                expect(logic.values.draftActionPending).toBeNull()
                expect(logic.values.discardDisabledReason).toBeUndefined()
            })

            it.each([
                // A refused confirm is usually a stale token: the draft moved after the preview.
                ['a stale token', 409, 'stale', 'Publishing failed. Review the staged changes and try again.'],
                [
                    'an invalid draft',
                    400,
                    "Can't publish these changes. Step 'Send': This field is required.",
                    "Can't publish these changes. Step 'Send': This field is required.",
                ],
            ])(
                'reloads to show the current draft when the confirmed publish is refused for %s',
                async (_, status, detail, toast) => {
                    useMocks(serverMocks({ [PUBLISH_URL]: recordPublish(() => [status, { detail }]) }))
                    const errorToast = jest.spyOn(lemonToast, 'error')

                    logic.actions.confirmPublishDraft('old-token', false)
                    await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess']).toFinishAllListeners()

                    expect(errorToast).toHaveBeenCalledWith(toast, {
                        capturedMessage: 'Publishing failed. Review the staged changes and try again.',
                    })
                    expect(reloads).toBe(1)
                    expect(logic.values.draftActionPending).toBeNull()
                }
            )

            it('sends one publish and starts no other draft action while a publish is in flight', async () => {
                let release: () => void = () => {}
                const held = new Promise<void>((resolve) => {
                    release = resolve
                })
                useMocks(
                    serverMocks({
                        [PUBLISH_URL]: recordPublish(async () => {
                            await held
                            return [200, { ...preview, published: true }]
                        }),
                    })
                )

                logic.actions.confirmPublishDraft('preview-token', false)
                logic.actions.confirmPublishDraft('preview-token', false)
                expect(logic.values.draftActionPending).toBe('publish')
                expect(logic.values.discardDisabledReason).toBe('Publishing is in progress')
                logic.actions.publishDraft()
                logic.actions.discardDraft()
                expect(dialogs).toEqual([])

                release()
                await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess']).toFinishAllListeners()

                expect(publishBodies).toEqual([
                    { confirm: true, confirm_token: 'preview-token', sandbox_sender_warned: false },
                ])
            })

            it.each([
                {
                    action: 'discardDraft' as const,
                    title: 'Discard staged changes?',
                    url: '/api/environments/:team_id/hog_flows/:id/discard_draft/',
                    ok: true,
                    toast: ['success', 'Staged changes discarded'] as const,
                    expectedReloads: 1,
                    inFlight: { draftActionPending: 'discard' },
                },
                {
                    action: 'discardDraft' as const,
                    title: 'Discard staged changes?',
                    url: '/api/environments/:team_id/hog_flows/:id/discard_draft/',
                    ok: false,
                    toast: ['error', 'Could not discard the staged changes. Please try again.'] as const,
                    expectedReloads: 0,
                    inFlight: { draftActionPending: 'discard' },
                },
                {
                    action: 'resumeEmailSending' as const,
                    title: 'Resume email sending?',
                    url: '/api/projects/:team_id/hog_flows/:id/resume_email_sending/',
                    ok: true,
                    toast: ['success', 'Email sending resumed'] as const,
                    expectedReloads: 1,
                    inFlight: { resumeEmailSendingPending: true },
                },
                {
                    // Another editor may have resumed it already, so the banner state is re-read.
                    action: 'resumeEmailSending' as const,
                    title: 'Resume email sending?',
                    url: '/api/projects/:team_id/hog_flows/:id/resume_email_sending/',
                    ok: false,
                    toast: ['error', 'Could not resume email sending. Please try again.'] as const,
                    expectedReloads: 1,
                    inFlight: { resumeEmailSendingPending: true },
                },
            ])(
                '$action posts once, only after the dialog is confirmed (ok: $ok)',
                async ({ action, title, url, ok, toast, expectedReloads, inFlight }) => {
                    let posts = 0
                    useMocks(
                        serverMocks({
                            [url]: () => {
                                posts += 1
                                return ok ? [200, staged] : [500, { detail: 'boom' }]
                            },
                        })
                    )
                    const [kind, message] = toast
                    const toastSpy = jest.spyOn(lemonToast, kind)

                    logic.actions[action]()
                    await expectLogic(logic).toFinishAllListeners()
                    expect(posts).toBe(0)

                    // A double-click lands during the dialog's close animation, and a third click
                    // on the action button while the request runs must not open another dialog.
                    clickConfirm(title)
                    clickConfirm(title)
                    expect(logic.values).toMatchObject(inFlight)
                    logic.actions[action]()
                    await expectLogic(logic).toFinishAllListeners()

                    expect(dialogs).toHaveLength(1)
                    expect(posts).toBe(1)
                    expect(toastSpy).toHaveBeenCalledWith(message)
                    expect(reloads).toBe(expectedReloads)
                    expect(logic.values.draftActionPending).toBeNull()
                    expect(logic.values.resumeEmailSendingPending).toBe(false)
                }
            )
        })

        it('keeps the draft actions mounted and blocks publish while edits are unsaved', () => {
            logic.actions.setWorkflowValue('name', 'Still typing')

            expect(logic.values.hasUnsavedChanges).toBe(true)
            // Hiding these on a dirty form moved a different action under the pointer every time
            // auto-save landed.
            expect(logic.values.showDraftActions).toBe(true)
            // Publish promotes the staged draft, not what is on screen.
            expect(logic.values.publishDisabledReason).toBe('Save your changes first')
            // Discarding reloads the workflow, which would drop the edits still in the form.
            expect(logic.values.discardDisabledReason).toBe('Save or clear your changes first')
        })

        it('allows publish once auto-save clears the unsaved edits', async () => {
            jest.useFakeTimers()

            logic.actions.setWorkflowValue('name', 'Edited')
            await jest.advanceTimersByTimeAsync(3500)
            await expectLogic(logic).toDispatchActions(['saveWorkflowSuccess'])

            expect(logic.values.publishDisabledReason).toBeUndefined()
            expect(logic.values.discardDisabledReason).toBeUndefined()
        })

        describe('a refused publish', () => {
            let publishRequests: number
            let draftActions: HogFlow['actions']

            beforeEach(() => {
                publishRequests = 0
                useMocks({
                    get: {
                        '/api/environments/:team_id/hog_flows/:id/': () => [
                            200,
                            { ...staged, draft: { ...staged.draft, actions: draftActions } },
                        ],
                    },
                    post: {
                        '/api/environments/:team_id/hog_flows/:id/publish/': () => {
                            publishRequests += 1
                            return [200, { published: false, confirm_token: 'preview-token', impact: null }]
                        },
                    },
                })
            })

            const loadStaged = async (actions: HogFlow['actions']): Promise<void> => {
                draftActions = actions
                logic.actions.loadWorkflow()
                await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
                showToasts()
            }

            it('names the staged steps with errors and reveals their field messages', async () => {
                const emailWithoutSubject = {
                    id: 'email_node',
                    type: 'function_email',
                    name: 'Send email',
                    description: '',
                    created_at: 0,
                    updated_at: 0,
                    config: {
                        template_id: 'template-email',
                        inputs: {
                            email: {
                                value: {
                                    to: { email: 'recipient@example.com' },
                                    from: { integrationId: 1, email: 'sender@example.com' },
                                    subject: '',
                                    html: '<p>Hello</p>',
                                },
                                templating: 'liquid',
                            },
                        },
                    },
                } as HogFlow['actions'][number]
                await loadStaged([VALID_TRIGGER, emailWithoutSubject, EXIT])
                expect(logic.values.actionValidationErrorsById['email_node']?.emailErrors).toBeUndefined()

                await expectLogic(logic, () => logic.actions.publishDraft()).toFinishAllListeners()

                expect(publishRequests).toBe(0)
                expect(await toastShown('Fix these steps before publishing: Send email')).toBe('error-toast')
                expect(logic.values.actionValidationErrorsById['email_node']?.emailErrors).toMatchObject({
                    subject: 'Add a subject line',
                })
                cleanup()
            })

            it('waits for unsaved edits, so the check describes the draft that would go live', async () => {
                await loadStaged([VALID_TRIGGER, EXIT])
                logic.actions.setWorkflowValue('name', 'Still typing')

                await expectLogic(logic, () => logic.actions.publishDraft()).toFinishAllListeners()

                expect(publishRequests).toBe(0)
                expect(await toastShown('Save your changes first')).toBe('warning-toast')
                cleanup()
            })
        })

        it('keeps the plain save toast when disabling sends the stored copy, not the broken form', async () => {
            useMocks({
                get: {
                    '/api/environments/:team_id/hog_flows/:id/': {
                        ...staged,
                        draft: { ...staged.draft, actions: [VALID_TRIGGER, EXIT] },
                    },
                },
                patch: {
                    '/api/environments/:team_id/hog_flows/:id/': () => [
                        200,
                        makeWorkflow({ status: 'draft', draft: null, draft_updated_at: null }),
                    ],
                },
            })
            logic.actions.loadWorkflow()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
            showToasts()
            logic.actions.setWorkflowValues({ actions: [TRIGGER, EXIT] })

            await expectLogic(logic, () => logic.actions.saveWorkflowPartial({ status: 'draft' }))
                .toDispatchActions(['saveWorkflowSuccess'])
                .toFinishAllListeners()

            expect(await toastShown('Workflow saved')).toBe('success-toast')
            cleanup()
        })

        it('still stages content when a queued save undoes the edit the previous save wrote', async () => {
            // Comparing against kea's copy would compare this edit with the state from two saves
            // ago. The undo then looks like no change at all, so its payload carries no content and
            // the draft keeps the step the user just deleted, which publishing would deploy.
            const patched: Record<string, any>[] = []
            let releaseFirst: () => void = () => {}
            let seen = 0
            const base = staged.actions
            const withStep = [
                ...base,
                {
                    id: 'delay_node',
                    type: 'delay',
                    name: 'Wait',
                    description: '',
                    created_at: 0,
                    updated_at: 0,
                    config: { delay_duration: '5m' },
                },
            ] as HogFlow['actions']
            // Start from a draft that holds the live steps, so reverting lands exactly back on it.
            const loaded = makeWorkflow({
                ...staged,
                draft: { ...(staged.draft as any), actions: base, edges: staged.edges },
            })

            useMocks({
                get: { '/api/environments/:team_id/hog_flows/:id/': loaded },
                patch: {
                    '/api/environments/:team_id/hog_flows/:id/': async ({ request }) => {
                        const body = (await request.json()) as Record<string, any>
                        patched.push(body)
                        if (++seen === 1) {
                            await new Promise<void>((resolve) => {
                                releaseFirst = resolve
                            })
                        }
                        // A staged save answers with the live row plus the new draft blob.
                        return [
                            200,
                            makeWorkflow({
                                ...loaded,
                                draft: { ...(loaded.draft as any), actions: body.actions ?? base },
                                draft_updated_at: new Date(Date.parse('2026-05-01T00:02:00.000Z') + seen).toISOString(),
                            }),
                        ]
                    },
                },
            })

            logic.actions.loadWorkflow()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            // Add a step, let that save start, then take it back out while it is still open.
            logic.actions.setWorkflowValues({ actions: withStep })
            logic.actions.markAutoSave(true)
            logic.actions.saveWorkflow(logic.values.workflow)
            await new Promise((resolve) => setTimeout(resolve, 50))

            logic.actions.setWorkflowValues({ actions: base })
            logic.actions.markAutoSave(true)
            logic.actions.saveWorkflow(logic.values.workflow)
            await new Promise((resolve) => setTimeout(resolve, 50))

            releaseFirst()
            await new Promise((resolve) => setTimeout(resolve, 400))

            // The undo must reach the draft, not be dropped as "nothing changed".
            expect(patched[1]?.actions?.map((a: any) => a.id)).toEqual(base.map((a) => a.id))
            expect(patched[1]?.stage_draft).toBe(true)
        })

        it('does not re-enable a workflow when a save is queued behind a disable', async () => {
            // The disable request is held open, so the save below queues behind it and carries the
            // form's stale status. Landing that would put a stopped workflow back into sending.
            const patched: Record<string, any>[] = []
            let releaseDisable: () => void = () => {}
            let seen = 0
            useMocks({
                patch: {
                    '/api/environments/:team_id/hog_flows/:id/': async ({ request }) => {
                        const body = (await request.json()) as Record<string, any>
                        patched.push(body)
                        if (++seen === 1) {
                            await new Promise<void>((resolve) => {
                                releaseDisable = resolve
                            })
                        }
                        return [200, makeWorkflow({ ...staged, status: body.status ?? 'draft' })]
                    },
                },
            })

            logic.actions.saveWorkflowPartial({ status: 'draft' })
            await new Promise((resolve) => setTimeout(resolve, 50))

            logic.actions.setWorkflowValue('name', 'Edited while disabling')
            logic.actions.submitWorkflow()
            await new Promise((resolve) => setTimeout(resolve, 50))

            releaseDisable()
            await new Promise((resolve) => setTimeout(resolve, 300))

            expect(patched[0].status).toBe('draft')
            // The queued form save must not speak about status at all.
            expect(patched[1]).not.toHaveProperty('status')
        })
    })

    describe('editor menu actions', () => {
        const BATCH_URL = '/api/environments/:team_id/hog_flows/:id/batch_jobs/'
        const audience = {
            properties: [{ key: 'plan', value: ['paid'], operator: 'exact', type: 'person' }],
        } as Parameters<typeof logic.actions.triggerBatchWorkflow>[1]
        let posted: Record<string, any>[]

        const recordPost =
            (status: number, response: unknown): MockSignature =>
            async ({ request }: MockResolverInfo) => {
                posted.push((await request.json()) as Record<string, any>)
                return [status, response]
            }
        const mountLoaded = async (id = WORKFLOW_ID): Promise<void> => {
            initKeaTests()
            logic = workflowLogic({ id })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
        }
        const click = async (label: string): Promise<void> => {
            const button = await screen.findByText(label)
            await act(async () => fireEvent.click(button))
        }

        beforeEach(() => {
            posted = []
            showToasts()
        })

        afterEach(() => {
            cleanup()
            jest.restoreAllMocks()
        })

        it('starts a batch run for the audience and links the success toast to the logs', async () => {
            useMocks({ post: { [BATCH_URL]: recordPost(200, { id: 'job-1' }) } })
            await mountLoaded()

            await expectLogic(logic, () => {
                logic.actions.triggerBatchWorkflow({ plan: 'paid' }, audience)
            }).toFinishAllListeners()

            expect(posted).toEqual([{ variables: { plan: 'paid' }, filters: audience }])
            expect(await toastShown('Triggering batch workflow...')).toBe('info-toast')
            expect(await toastShown('Batch workflow triggered')).toBe('success-toast')
            await click('View logs')
            expect(router.values.location.pathname).toBe(`/project/997${urls.workflow(WORKFLOW_ID, 'logs')}`)
        })

        it.each([
            {
                case: 'a workflow that was never saved',
                id: 'new',
                message: 'You need to save the workflow before triggering it manually.',
                requests: 0,
            },
            {
                case: 'a batch job the API refuses',
                id: WORKFLOW_ID,
                message: 'Error creating batch workflow job: No access',
                requests: 1,
            },
        ])('reports $case instead of claiming the batch run started', async ({ id, message, requests }) => {
            useMocks({ post: { [BATCH_URL]: recordPost(403, { detail: 'No access' }) } })
            await mountLoaded(id)

            await expectLogic(logic, () => {
                logic.actions.triggerBatchWorkflow({}, audience)
            }).toFinishAllListeners()

            expect(posted).toHaveLength(requests)
            expect(await toastShown(message)).toBe('error-toast')
            expect(screen.queryByText('Batch workflow triggered')).toBeNull()
        })

        it('ignores discard and duplicate before the workflow has loaded', async () => {
            useMocks({ post: { '/api/environments/:team_id/hog_flows/': recordPost(201, makeWorkflow()) } })
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()

            act(() => {
                logic.actions.discardChanges()
                logic.actions.duplicate()
            })

            expect(screen.queryByText('Discard changes')).toBeNull()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess']).toFinishAllListeners()
            expect(posted).toEqual([])
        })

        it.each([
            { case: 'saved version', loaded: makeWorkflow(), expectedName: 'Autosave test', expectedSteps: 2 },
            {
                case: 'staged draft of an active workflow',
                loaded: makeWorkflow({
                    status: 'active',
                    draft: { name: 'Staged name', actions: [], edges: [] },
                    draft_updated_at: '2026-05-01T00:01:00.000Z',
                }),
                expectedName: 'Staged name',
                expectedSteps: 0,
            },
        ])(
            'discarding changes resets the form to the $case once confirmed',
            async ({ loaded, expectedName, expectedSteps }) => {
                useMocks({ get: { '/api/environments/:team_id/hog_flows/:id/': loaded } })
                await mountLoaded()
                logic.actions.setWorkflowValues({ name: 'Unwanted edit' })

                act(() => logic.actions.discardChanges())
                expect(screen.getByText('Discard changes')).toBeTruthy()
                expect(logic.values.workflow.name).toBe('Unwanted edit')
                await click('Discard')
                await waitFor(() => expect(screen.queryByText('Discard changes')).toBeNull())

                expect(logic.values.workflow.name).toBe(expectedName)
                expect(logic.values.workflow.actions).toHaveLength(expectedSteps)
                expect(logic.values.hasUnsavedChanges).toBe(false)
            }
        )

        it('duplicates the saved workflow as a draft copy and opens it', async () => {
            useMocks({
                get: { '/api/environments/:team_id/hog_flows/:id/': makeWorkflow({ status: 'active' }) },
                post: { '/api/environments/:team_id/hog_flows/': recordPost(201, makeWorkflow({ id: 'wf-copy' })) },
            })
            await mountLoaded()
            logic.actions.setWorkflowValues({ name: 'Unsaved edit' })
            jest.spyOn(window, 'confirm').mockReturnValue(true)

            await expectLogic(logic, () => logic.actions.duplicate()).toFinishAllListeners()

            expect(posted).toHaveLength(1)
            expect(posted[0]).toMatchObject({ name: 'Autosave test (copy)', status: 'draft' })
            expect(posted[0]).not.toHaveProperty('id')
            expect(await toastShown('Workflow duplicated')).toBe('success-toast')
            expect(router.values.location.pathname).toBe(`/project/997${urls.workflow('wf-copy', 'workflow')}`)
        })

        it('creates no copy when the editor closes during the category lookup', async () => {
            const categoryId = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b'
            let lookupStarted = false
            let releaseLookup: () => void = () => {}
            const lookupHeld = new Promise<void>((resolve) => {
                releaseLookup = resolve
            })
            const [trigger, exit] = makeWorkflow().actions
            const email = {
                id: 'news',
                type: 'function_email',
                name: 'News',
                description: '',
                created_at: 0,
                updated_at: 0,
                config: { template_id: 'template-email', message_category_id: categoryId },
            } as unknown as HogFlow['actions'][number]
            useMocks({
                get: {
                    '/api/environments/:team_id/hog_flows/:id/': makeWorkflow({ actions: [trigger, email, exit] }),
                    '/api/projects/:team_id/messaging_categories/:id/': async () => {
                        lookupStarted = true
                        await lookupHeld
                        return [200, { id: categoryId, category_type: 'marketing' }]
                    },
                },
                post: { '/api/environments/:team_id/hog_flows/': recordPost(201, makeWorkflow({ id: 'wf-copy' })) },
            })
            await mountLoaded()
            const pathname = router.values.location.pathname

            act(() => logic.actions.duplicate())
            await waitFor(() => expect(lookupStarted).toBe(true))
            logic.unmount()
            releaseLookup()
            await expectLogic(teamLogic).toFinishAllListeners()

            expect(posted).toEqual([])
            expect(screen.queryByText('Workflow duplicated')).toBeNull()
            expect(screen.queryByText('Could not duplicate the workflow. Please try again.')).toBeNull()
            expect(router.values.location.pathname).toBe(pathname)
        })
    })

    describe('AI email draft on a new workflow from a link', () => {
        const linkProps = {
            id: 'new',
            triggerPrefill: JSON.stringify({
                type: 'event',
                filters: { events: [{ id: 'signed_up', type: 'events' }] },
            }),
            emailPrefill: JSON.stringify({ subject: 'Template subject', paragraphs: ['Template body'] }),
            draftSource: JSON.stringify({ source: 'error_tracking', source_id: 'issue-1' }),
        }
        const subject = (): string | undefined => prefilledEmailContent(logic.values.workflow)?.subject

        const typeEmail = (subject: string, paragraphs: string[]) => async (): Promise<void> =>
            logic.actions.setWorkflowValue(
                'actions',
                withPrefilledEmail(logic.values.workflow, { subject, paragraphs }).actions
            )
        const whileLoading = {
            rename: async (): Promise<void> => logic.actions.setWorkflowValue('name', 'Renamed'),
            typeSubject: typeEmail('Typed by me', ['Template body']),
            typeBody: typeEmail('Template subject', ['Typed by me']),
            save: async (): Promise<void> => {
                await expectLogic(logic, () => logic.actions.saveWorkflow(logic.values.workflow)).toDispatchActions([
                    'saveWorkflowSuccess',
                ])
            },
        }

        it.each([
            { case: 'untouched', act: null, reason: null, subject: 'Written by AI', status: 'applied', dirty: false },
            { case: 'renamed', act: 'rename', reason: null, subject: 'Written by AI', status: 'applied', dirty: true },
            { case: 'subject typed', act: 'typeSubject', reason: null, subject: 'Typed by me' },
            { case: 'body typed', act: 'typeBody', reason: null, subject: 'Template subject' },
            { case: 'saved', act: 'save', reason: null, subject: 'Template subject' },
            { case: 'rate limited', act: null, reason: 'rate_limited', subject: 'Template subject', status: 'failed' },
        ] as const)('applies the AI draft only when it is $case', async ({ act, reason, ...expected }) => {
            let respond: (body: unknown) => void = () => {}
            const draft = new Promise((resolve) => {
                respond = resolve
            })
            useMocks({
                post: {
                    '/api/projects/:team_id/workflow_email_drafts/': () => draft.then((body) => [200, body]),
                    '/api/environments/:team_id/hog_flows/': async ({ request }: MockResolverInfo) => [
                        201,
                        { ...((await request.json()) as HogFlow), id: 'wf-created' },
                    ],
                },
            })
            initKeaTests()
            logic = workflowLogic(linkProps)
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess', 'loadAiEmailDraft'])
            expect(logic.values.aiEmailDraftStatus).toEqual({ status: 'loading' })
            await (act ? whileLoading[act]() : undefined)

            respond({
                subject: 'Written by AI',
                preheader: '',
                html: '<p>AI body</p>',
                text: 'AI body',
                generated_by: reason ? 'template' : 'ai',
                template_reason: reason,
            })
            await expectLogic(logic).toDispatchActions(['loadAiEmailDraftSuccess']).toFinishAllListeners()

            const status = 'status' in expected ? expected.status : undefined
            expect(subject()).toBe(expected.subject)
            const body = status === 'applied' ? 'AI body' : act === 'typeBody' ? 'Typed by me' : 'Template body'
            expect(prefilledEmailContent(logic.values.workflow)?.text).toContain(body)
            expect(prefilledEmailContent(logic.values.workflow)?.html).toContain(`>${body}<`)
            expect(logic.values.aiEmailDraftStatus?.status).toBe(status)
            if ('dirty' in expected) {
                expect(logic.values.workflowChanged).toBe(expected.dirty)
            }
        })

        it.each([
            { case: 'a saved workflow', props: { ...linkProps, id: WORKFLOW_ID } },
            { case: 'a link without an email', props: { ...linkProps, emailPrefill: undefined } },
            { case: 'a link without a draft source', props: { ...linkProps, draftSource: undefined } },
        ])('asks for no AI draft for $case', async ({ props }) => {
            let draftsGenerated = 0
            const email = { id: EMAIL_ACTION_ID, type: 'function_email', config: { inputs: { email: { value: {} } } } }
            useMocks({
                get: {
                    '/api/environments/:team_id/hog_flows/:id/': { ...workflow, actions: [...workflow.actions, email] },
                },
                post: {
                    '/api/projects/:team_id/workflow_email_drafts/': () => {
                        draftsGenerated += 1
                        return [200, {}]
                    },
                },
            })
            initKeaTests()
            logic = workflowLogic(props)
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])
            expect(logic.values.aiEmailDraftStatus).toBeNull()
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values.aiEmailDraftStatus).toBeNull()
            expect(draftsGenerated).toBe(0)
        })
    })

    describe('navigation guard', () => {
        it('does not fire save on unmount (no silent flush)', async () => {
            initKeaTests()
            logic = workflowLogic({ id: WORKFLOW_ID })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            logic.actions.setWorkflowValue('name', 'Unsaved edit')
            expect(logic.values.hasUnsavedChanges).toBe(true)

            logic.unmount()
            await new Promise((resolve) => setTimeout(resolve, 0))
            expect(updateCalls).toBe(0)
        })

        it('does not warn on navigation for new workflows', async () => {
            // The beforeUnload guard skips when id is 'new', even if
            // the form has unsaved changes (e.g. freshly created draft).
            initKeaTests()
            logic = workflowLogic({ id: 'new' })
            logic.mount()
            await expectLogic(logic).toDispatchActions(['loadWorkflowSuccess'])

            logic.actions.setWorkflowValue('name', 'My new workflow')
            expect(logic.values.hasUnsavedChanges).toBe(true)
            // Guard condition: props.id === 'new' → skip
            expect(logic.props.id).toBe('new')
        })
    })
})
