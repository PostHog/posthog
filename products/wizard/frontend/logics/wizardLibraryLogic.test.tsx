import { MOCK_DEFAULT_USER } from 'lib/api.mock'
import { installMockEventSource } from 'lib/wizard-sync/eventSource.mock'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { ApiError } from 'lib/api'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { projectLogic } from 'scenes/projectLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { WizardRunsEmptyState } from '../components/run/WizardRunsEmptyState'
import { wizardRegistryList, wizardRunsCreate } from '../generated/api'
import type { WizardProgramApi, WizardRunApi } from '../generated/api.schemas'
import { WIZARD_SPEND_AUDIT_PROGRAM_ID } from '../lib/wizardPrograms'
import { wizardLibraryLogic } from './wizardLibraryLogic'
import { wizardRunDetailsLogic } from './wizardRunDetailsLogic'
import { wizardRunSyncLogic } from './wizardRunSyncLogic'

jest.mock('lib/utils/copyToClipboard', () => ({
    copyToClipboard: jest.fn(),
}))

jest.mock('../generated/api', () => ({
    wizardRegistryList: jest.fn(),
    wizardRunsCreate: jest.fn(),
    wizardRunsList: jest.fn().mockResolvedValue({ count: 0, next: null, previous: null, results: [] }),
    getWizardRunsStreamRetrieveUrl: (projectId: string, runId: string) =>
        `/api/projects/${projectId}/wizard/runs/${runId}/stream/`,
}))

const mockWizardRegistryList = wizardRegistryList as jest.Mock
const mockWizardRunsCreate = wizardRunsCreate as jest.Mock

const program: WizardProgramApi = {
    id: 'posthog-integration',
    name: 'PostHog integration',
    description: 'Set up PostHog',
    wizard_version: '2.67.0',
    command: [],
    tags: [],
    required_programs: [],
    supported_environments: ['local', 'cloud'],
}

const localProgram: WizardProgramApi = {
    ...program,
    id: 'local-program',
    name: 'Local program',
    supported_environments: ['local'],
}

const spendAuditProgram: WizardProgramApi = {
    ...program,
    id: WIZARD_SPEND_AUDIT_PROGRAM_ID,
    name: 'Spend audit',
    supported_environments: ['cloud'],
}
function makeRun(overrides: Partial<WizardRunApi> = {}): WizardRunApi {
    return {
        id: 'run-new',
        team_id: 1,
        created_by_id: 1,
        created_by: { id: 1, first_name: 'Ada', last_name: 'Lovelace', email: 'ada@example.com' },
        environment: 'cloud',
        workspace: { type: 'git_repository', repository: 'example/private-project' },
        program,
        status: 'created',
        error_code: null,
        error_message: null,
        stage: 'dispatching',
        created_at: '2026-08-26T10:00:00Z',
        updated_at: null,
        started_at: null,
        finished_at: null,
        deadline_at: null,
        app_selection: null,
        ...overrides,
    }
}

describe('wizardLibraryLogic', () => {
    let logic: ReturnType<typeof wizardLibraryLogic.build>

    beforeEach(async () => {
        useMocks({
            get: {
                '/api/environments/:team_id/integrations/': () => [200, { results: [] }],
            },
        })
        jest.spyOn(console, 'error').mockImplementation()
        initKeaTests()
        mockWizardRegistryList.mockResolvedValue({
            count: 3,
            next: null,
            previous: null,
            results: [program, localProgram, spendAuditProgram],
        })
        mockWizardRunsCreate.mockReset().mockResolvedValue(makeRun())
        jest.spyOn(posthog, 'capture').mockClear()
        jest.mocked(copyToClipboard).mockReset().mockResolvedValue(true)
        await expectLogic(projectLogic).toMatchValues({ currentProjectId: expect.any(Number) })
        logic = wizardLibraryLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        preflightLogic.actions.loadPreflightSuccess({ wizard_cloud_run_available: true } as any)
    })

    afterEach(() => {
        cleanup()
        logic.unmount()
        jest.restoreAllMocks()
    })

    it('hides local-only programs and the spend audit, which only the billing page starts', () => {
        expect(logic.values.filteredPrograms).toEqual([program])
    })

    it.each([true, false])('tracks command copies only when the clipboard succeeds: %s', async (copied) => {
        jest.mocked(copyToClipboard).mockResolvedValue(copied)
        logic.actions.selectProgram(program)
        logic.actions.copyCommand()
        await expectLogic(logic).toFinishAllListeners()

        const events = jest.mocked(posthog.capture).mock.calls.filter(([event]) => event === 'wizard command copied')
        expect(events).toHaveLength(copied ? 1 : 0)
        if (copied) {
            expect(events[0][1]).toEqual(
                expect.objectContaining({
                    program_id: program.id,
                    version: '2.67.0',
                    run_surface: 'local',
                    command: 'default',
                })
            )
            expect(events[0][1]).not.toHaveProperty('task_run_id')
            expect(JSON.stringify(events)).not.toContain('npx')
        }
    })

    it('creates a serializable cloud request after opening the Library from the empty state', async () => {
        render(
            <Provider>
                <WizardRunsEmptyState onOpenLibrary={logic.actions.openLibrary} />
            </Provider>
        )
        fireEvent.click(screen.getByText('Open Wizard Library'), { view: window })
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.selectProgram(program)
        logic.actions.setRepository('example/project')
        logic.actions.createRun()
        await expectLogic(logic).toFinishAllListeners()

        expect(mockWizardRunsCreate).toHaveBeenCalledTimes(1)
        const body = mockWizardRunsCreate.mock.calls[0][1]
        expect(typeof body.idempotency_key).toBe('string')
        expect(() => JSON.stringify(body)).not.toThrow()
    })

    it('reuses the idempotency key after a failed cloud request', async () => {
        mockWizardRunsCreate.mockRejectedValue(new ApiError('private response content', 429))
        logic.actions.openLibrary()
        const idempotencyKey = logic.values.createRunIdempotencyKey
        expect(typeof idempotencyKey).toBe('string')
        logic.actions.selectProgram(program)
        logic.actions.setRepository('posthog/posthog')

        logic.actions.createRun()
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.createRun()
        await expectLogic(logic).toFinishAllListeners()

        expect(mockWizardRunsCreate).toHaveBeenCalledTimes(2)
        expect(mockWizardRunsCreate.mock.calls[0][1].idempotency_key).toBe(idempotencyKey)
        expect(mockWizardRunsCreate.mock.calls[1][1].idempotency_key).toBe(idempotencyKey)
        const events = jest
            .mocked(posthog.capture)
            .mock.calls.filter(([event]) => event.startsWith('wizard run create'))
        expect(events.map(([event]) => event)).toEqual([
            'wizard run create requested',
            'wizard run create failed',
            'wizard run create requested',
            'wizard run create failed',
        ])
        expect(events[1][1]).toEqual(
            expect.objectContaining({ http_status: 429, run_surface: 'cloud', version: '2.67.0' })
        )
        expect(JSON.stringify(events)).not.toContain('private response content')
        expect(JSON.stringify(events)).not.toContain('posthog/posthog')
    })

    it('does not create a server run for local execution', async () => {
        logic.actions.openLibrary()
        logic.actions.selectProgram(program)
        logic.actions.setLibraryEnvironment('local')

        logic.actions.createRun()
        await expectLogic(logic).toFinishAllListeners()

        expect(mockWizardRunsCreate).not.toHaveBeenCalled()
        expect(posthog.capture).not.toHaveBeenCalledWith('wizard run create requested', expect.anything())
    })

    it('runs the program version shown in the Library', async () => {
        logic.actions.openLibrary()
        logic.actions.selectProgram(program)
        logic.actions.setRepository('posthog/posthog')

        logic.actions.createRun()
        await expectLogic(logic).toFinishAllListeners()

        expect(mockWizardRunsCreate.mock.calls[0][1].wizard_version).toBe('2.67.0')
    })

    it('does not open the cloud-only Library when cloud runs are unavailable', async () => {
        preflightLogic.actions.loadPreflightSuccess({ wizard_cloud_run_available: false } as any)

        logic.actions.openLibrary()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.isLibraryOpen).toBe(false)
        expect(mockWizardRunsCreate).not.toHaveBeenCalled()
    })

    it('follows the new run and updates shared run state immediately after a successful start', async () => {
        const projectId = String(projectLogic.values.currentProjectId)
        const createdRun = makeRun({ team_id: Number(projectId), created_by_id: MOCK_DEFAULT_USER.id })
        mockWizardRunsCreate.mockResolvedValueOnce(createdRun)
        const restoreEventSource = installMockEventSource()
        const sync = wizardRunSyncLogic({ projectId })
        sync.mount()
        await expectLogic(sync).toFinishAllListeners()
        const detailsLogic = wizardRunDetailsLogic()
        detailsLogic.mount()
        try {
            logic.actions.openLibrary()
            logic.actions.selectProgram(program)
            logic.actions.setRepository('posthog/posthog')

            logic.actions.createRun()
            await expectLogic(logic).toFinishAllListeners()

            expect(detailsLogic.values.selectedRunSummary?.id).toBe('run-new')
            expect(sync.values.userRuns).toEqual([createdRun])
            expect(sync.values.activeUserRuns).toEqual([createdRun])
            expect(posthog.capture).not.toHaveBeenCalledWith('wizard run create succeeded', expect.anything())
            expect(posthog.capture).not.toHaveBeenCalledWith('setup wizard finished', expect.anything())
            expect(JSON.stringify(jest.mocked(posthog.capture).mock.calls)).not.toContain('example/private-project')
        } finally {
            detailsLogic.unmount()
            sync.unmount()
            restoreEventSource()
        }
    })

    it('never selects the spend audit when it is the first cloud program in the registry', async () => {
        logic.unmount()
        mockWizardRegistryList.mockResolvedValue({
            count: 2,
            next: null,
            previous: null,
            results: [spendAuditProgram, program],
        })
        logic = wizardLibraryLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.selectedProgram?.id).toBe('posthog-integration')
    })

    it('selects the retried program after the registry reloads', async () => {
        mockWizardRegistryList.mockResolvedValue({
            count: 3,
            next: null,
            previous: null,
            results: [program, localProgram, spendAuditProgram],
        })
        const run = makeRun({ id: 'run-old' })

        logic.actions.runAgain(run as any)
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.isLibraryOpen).toBe(true)
        expect(logic.values.selectedProgram?.id).toBe('posthog-integration')
    })

    it('marks the selection unavailable when the retried program is gone', async () => {
        mockWizardRegistryList.mockResolvedValue({
            count: 1,
            next: null,
            previous: null,
            results: [localProgram],
        })
        const run = makeRun({ id: 'run-old' })

        logic.actions.runAgain(run as any)
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.selectedProgram).toBeNull()
        expect(logic.values.programSelectionInvalidated).toBe(true)
    })
})
