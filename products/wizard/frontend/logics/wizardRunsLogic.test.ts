import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { projectLogic } from 'scenes/projectLogic'

import { initKeaTests } from '~/test/init'

import { wizardRunsList } from '../generated/api'
import type { WizardRunApi } from '../generated/api.schemas'
import { wizardRunsLogic } from './wizardRunsLogic'

jest.mock('../generated/api', () => ({ wizardRunsList: jest.fn() }))

const mockWizardRunsList = wizardRunsList as jest.Mock

type WizardRunsResponse = Awaited<ReturnType<typeof wizardRunsList>>

function makeRun(id = 'run-1'): WizardRunApi {
    return {
        id,
        team_id: 1,
        created_by_id: 1,
        created_by: { id: 1, first_name: 'Ada', last_name: 'Lovelace', email: 'ada@example.com' },
        environment: 'cloud',
        workspace: { type: 'git_repository', repository: 'posthog/posthog' },
        program: {
            id: 'posthog-integration',
            name: 'PostHog integration',
            description: 'Set up PostHog',
            wizard_version: '2.6.0',
            command: [],
            tags: [],
            required_programs: [],
            supported_environments: ['local', 'cloud'],
        },
        status: 'running',
        error_code: null,
        error_message: null,
        stage: 'executing_wizard',
        created_at: '2026-08-26T10:00:00Z',
        updated_at: '2026-08-26T10:01:00Z',
        started_at: '2026-08-26T10:00:30Z',
        finished_at: null,
        deadline_at: '2026-08-26T11:00:00Z',
        outcome: null,
        outcome_reason: null,
    }
}

function deferred<T>(): { promise: Promise<T>; resolve: (value: T) => void } {
    let resolve!: (value: T) => void
    const promise = new Promise<T>((promiseResolve) => {
        resolve = promiseResolve
    })
    return { promise, resolve }
}

describe('wizardRunsLogic', () => {
    let logic: ReturnType<typeof wizardRunsLogic.build>

    beforeEach(async () => {
        initKeaTests()
        jest.spyOn(posthog, 'capture').mockClear()
        mockWizardRunsList.mockReset()
        mockWizardRunsList.mockResolvedValue({ count: 1, next: null, previous: null, results: [makeRun()] })
        await expectLogic(projectLogic).toMatchValues({ currentProjectId: expect.any(Number) })
        logic = wizardRunsLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        jest.restoreAllMocks()
    })

    it('keeps resolved rows visible during background polling', async () => {
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({
                runsInitialLoading: false,
                runs: [expect.objectContaining({ id: 'run-1' })],
            })

        mockWizardRunsList.mockReturnValue(new Promise(() => {}))
        logic.actions.loadRuns()

        await expectLogic(logic).toMatchValues({
            runsLoading: true,
            runsInitialLoading: false,
            runs: [expect.objectContaining({ id: 'run-1' })],
        })
    })

    it('keeps the newest overlapping response', async () => {
        await expectLogic(logic).toFinishAllListeners()
        const olderRequest = deferred<WizardRunsResponse>()
        const newerRequest = deferred<WizardRunsResponse>()
        mockWizardRunsList.mockImplementationOnce(() => olderRequest.promise)
        mockWizardRunsList.mockImplementationOnce(() => newerRequest.promise)

        logic.actions.loadRuns()
        logic.actions.loadRuns()
        newerRequest.resolve({ count: 1, next: null, previous: null, results: [makeRun('newer-run')] })
        await Promise.resolve()
        await Promise.resolve()

        expect(logic.values.runs).toEqual([expect.objectContaining({ id: 'newer-run' })])

        olderRequest.resolve({ count: 1, next: null, previous: null, results: [makeRun('older-run')] })
        await Promise.resolve()
        await Promise.resolve()

        expect(logic.values.runs).toEqual([expect.objectContaining({ id: 'newer-run' })])
    })

    it('loads every page before filtering runs', async () => {
        await expectLogic(logic).toFinishAllListeners()
        mockWizardRunsList.mockClear()
        const firstPage = Array.from({ length: 100 }, (_, index) => makeRun(`run-${index}`))
        mockWizardRunsList
            .mockResolvedValueOnce({ count: 101, next: 'next', previous: null, results: firstPage })
            .mockResolvedValueOnce({ count: 101, next: null, previous: 'previous', results: [makeRun('run-100')] })

        logic.actions.loadRuns()

        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ runs: [...firstPage, makeRun('run-100')] })
        expect(mockWizardRunsList).toHaveBeenNthCalledWith(1, expect.any(String), { limit: 100, offset: 0 })
        expect(mockWizardRunsList).toHaveBeenNthCalledWith(2, expect.any(String), { limit: 100, offset: 100 })
    })

    it('merges a background poll into the cached list without reloading old pages', async () => {
        await expectLogic(logic).toFinishAllListeners()

        mockWizardRunsList.mockResolvedValueOnce({
            count: 2,
            next: null,
            previous: null,
            results: [makeRun('run-new')],
        })

        logic.actions.loadRuns({ poll: true })

        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({
                runs: [expect.objectContaining({ id: 'run-new' }), expect.objectContaining({ id: 'run-1' })],
            })
        expect(mockWizardRunsList).toHaveBeenCalledTimes(2)
    })

    it('shows the initial loading state during a retry after a failed load', async () => {
        await expectLogic(logic).toFinishAllListeners()
        logic.unmount()

        mockWizardRunsList.mockRejectedValueOnce(new Error('boom'))
        logic = wizardRunsLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.runsFailed).toBe(true)

        mockWizardRunsList.mockReturnValue(new Promise(() => {}))
        logic.actions.loadRuns({ poll: false })

        await expectLogic(logic).toMatchValues({ runsInitialLoading: true })
    })

    it('searches runs by repository name', async () => {
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.setSearch('posthog/posthog')

        await expectLogic(logic).toMatchValues({
            filteredRuns: [expect.objectContaining({ id: 'run-1' })],
        })
    })

    it('distinguishes filtered results from an empty run history', async () => {
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.setSearch('missing program')

        await expectLogic(logic).toMatchValues({
            filteredRuns: [],
            hasRunFilters: true,
            runs: [expect.objectContaining({ id: 'run-1' })],
        })
    })

    it('tracks table controls', async () => {
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.setSearch('setup')
        logic.actions.setEnvironment('cloud')
        logic.actions.setStatus('running')
        logic.actions.trackPagination(1, 2)
        logic.actions.openWorkspace(makeRun(), 'https://github.com/posthog/posthog')

        expect(posthog.capture).toHaveBeenCalledWith('wizard run datatable searched', { query: 'setup' })
        expect(posthog.capture).toHaveBeenCalledWith('wizard run datatable filters changed', {
            environment: 'cloud',
            status: 'running',
        })
        expect(posthog.capture).toHaveBeenCalledWith('wizard run datatable paginated', { page: 1, next_page: 2 })
        expect(posthog.capture).toHaveBeenCalledWith('wizard run datatable workspace opened', {
            workspace_type: 'git_repository',
            url: 'https://github.com/posthog/posthog',
        })
    })
})
