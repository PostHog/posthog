import { MOCK_DEFAULT_USER } from 'lib/api.mock'

import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { LemonDialog } from '@posthog/lemon-ui'

import { ApiError } from 'lib/api'
import { projectLogic } from 'scenes/projectLogic'
import { urls } from 'scenes/urls'

import { initKeaTests } from '~/test/init'

import { wizardRunsPartialUpdate, wizardRunsProjectSelectionCreate, wizardRunsRetrieve } from '../generated/api'
import type {
    WizardRunApi,
    WizardRunGitDiffArtifactApi,
    WizardRunProjectOptionApi,
    WizardRunProjectSelectionApi,
} from '../generated/api.schemas'
import { loadWizardRunArtifactContent, loadWizardRunArtifacts } from '../lib/wizardApi'
import { wizardRunDetailsLogic } from './wizardRunDetailsLogic'
import { wizardRunsLogic } from './wizardRunsLogic'

jest.mock('../generated/api', () => ({
    wizardRunsList: jest.fn().mockResolvedValue({ count: 0, next: null, previous: null, results: [] }),
    wizardRunsPartialUpdate: jest.fn(),
    wizardRunsProjectSelectionCreate: jest.fn(),
    wizardRunsRetrieve: jest.fn(),
}))

jest.mock('../lib/wizardApi', () => ({
    loadWizardRunArtifactContent: jest.fn(),
    loadWizardRunArtifacts: jest.fn(),
}))

const mockLoadWizardRunArtifactContent = loadWizardRunArtifactContent as jest.Mock
const mockLoadWizardRunArtifacts = loadWizardRunArtifacts as jest.Mock
const mockWizardRunsRetrieve = wizardRunsRetrieve as jest.Mock
const mockAnswerProjectSelection = wizardRunsProjectSelectionCreate as jest.Mock

const RUN_ID = '0199a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b'

const gitDiffArtifact: WizardRunGitDiffArtifactApi = {
    id: 'artifact-1',
    team_id: 1,
    run_id: RUN_ID,
    artifact_type: 'git_diff',
    size_bytes: 512,
    content_hash: 'diff-hash',
    additions: 2,
    removals: 1,
    created_at: '2026-08-26T10:02:00Z',
}

function makeRun(): WizardRunApi {
    return {
        id: RUN_ID,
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
        project_selection: null,
    }
}

function projectOption(path: string, eligible = true): WizardRunProjectOptionApi {
    return {
        path,
        framework: eligible ? 'nextjs' : null,
        framework_name: eligible ? 'Next.js' : null,
        eligible,
        pickable: false,
        exclusion_reason: eligible ? null : 'workspace-root',
        exclusion_label: eligible ? null : 'The workspace root',
        is_main_app: path === 'apps/web',
        is_run_project: path === '.',
    }
}

function pendingSelection(): WizardRunProjectSelectionApi {
    return {
        program_id: 'posthog-integration',
        projects: [projectOption('.', false), projectOption('apps/web'), projectOption('apps/api')],
        default_project: 'apps/web',
        selected_project: null,
        picked_by: null,
        expires_at: '2026-08-26T10:06:00Z',
        nothing_to_set_up_reason: null,
        nothing_to_set_up_message: null,
    }
}

describe('wizardRunDetailsLogic', () => {
    let logic: ReturnType<typeof wizardRunDetailsLogic.build>

    beforeEach(async () => {
        initKeaTests()
        jest.spyOn(posthog, 'capture').mockClear()
        mockWizardRunsRetrieve.mockReset()
        mockAnswerProjectSelection.mockReset()
        mockLoadWizardRunArtifactContent.mockReset()
        mockLoadWizardRunArtifacts.mockReset()
        mockWizardRunsRetrieve.mockResolvedValue(makeRun())
        mockLoadWizardRunArtifactContent.mockResolvedValue('diff content')
        mockLoadWizardRunArtifacts.mockResolvedValue([])
        await expectLogic(projectLogic).toMatchValues({ currentProjectId: expect.any(Number) })
        logic = wizardRunDetailsLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        jest.restoreAllMocks()
    })

    it.each(['wizard_datatable', 'wizard_sidebar'] as const)(
        'loads details and artifacts from %s even outside the filtered table page',
        async (source) => {
            if (source === 'wizard_sidebar') {
                wizardRunsLogic.actions.loadRunsSuccess(
                    Array.from({ length: 30 }, (_, index) => ({ ...makeRun(), id: `other-${index}` }))
                )
                wizardRunsLogic.actions.setSearch('no matching runs')
                router.actions.push(urls.wizardRuns(), { run: RUN_ID })
            } else {
                logic.actions.selectRun(makeRun(), source)
            }

            await expectLogic(logic)
                .toFinishAllListeners()
                .toMatchValues({
                    selectedRun: expect.objectContaining({ id: RUN_ID }),
                    selectedRunArtifacts: [],
                    selectedRunArtifactsInitialLoading: false,
                })

            expect(mockWizardRunsRetrieve).toHaveBeenCalledWith(expect.any(String), RUN_ID)
            expect(mockWizardRunsRetrieve).toHaveBeenCalledTimes(1)
            expect(mockLoadWizardRunArtifacts).toHaveBeenCalledWith(expect.any(String), RUN_ID)
            expect(mockLoadWizardRunArtifactContent).not.toHaveBeenCalled()
            expect(posthog.capture).toHaveBeenCalledWith(
                'wizard run detail dialog opened',
                expect.objectContaining({
                    wizard_run_id: RUN_ID,
                    task_run_id: RUN_ID,
                    run_surface: 'cloud',
                    version: '2.6.0',
                    source,
                })
            )

            if (source === 'wizard_sidebar') {
                router.actions.push(urls.wizardRuns())
            } else {
                logic.actions.selectRun(null)
            }
            expect(logic.values.selectedRun).toBeNull()
            expect(posthog.capture).toHaveBeenCalledWith(
                'wizard run detail dialog closed',
                expect.objectContaining({ wizard_run_id: RUN_ID })
            )
        }
    )

    it.each(['back', 'another selection'] as const)('does not reopen a delayed linked run after %s', async (change) => {
        let resolveRun!: (run: WizardRunApi) => void
        const otherRun = { ...makeRun(), id: 'other-run' }
        mockWizardRunsRetrieve
            .mockReturnValueOnce(new Promise<WizardRunApi>((resolve) => (resolveRun = resolve)))
            .mockResolvedValue(otherRun)
        router.actions.push(urls.wizardRuns(), { run: RUN_ID })
        if (change === 'back') {
            router.actions.push(urls.wizardRuns())
        } else {
            logic.actions.selectRun(otherRun, 'wizard_datatable')
        }
        resolveRun(makeRun())
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.selectedRunId).toBe(change === 'back' ? null : otherRun.id)
    })

    it('ignores a linked run value that is not a run id', async () => {
        router.actions.push(urls.wizardRuns(), { run: `../../../2/wizard/runs/${RUN_ID}` })
        await expectLogic(logic).toFinishAllListeners()
        expect(mockWizardRunsRetrieve).not.toHaveBeenCalled()
        expect(logic.values.selectedRunId).toBeNull()
    })

    it('loads git diff content only after the artifact is opened', async () => {
        mockLoadWizardRunArtifacts.mockResolvedValue([gitDiffArtifact])
        logic.actions.selectRun(makeRun())
        await expectLogic(logic).toFinishAllListeners()

        expect(mockLoadWizardRunArtifactContent).not.toHaveBeenCalled()

        logic.actions.openRunDiff(gitDiffArtifact)

        await expectLogic(logic).toFinishAllListeners().toMatchValues({
            selectedRunDiffArtifactId: 'artifact-1',
            selectedRunDiffContent: 'diff content',
            runDiffLoading: false,
        })
        expect(mockLoadWizardRunArtifactContent).toHaveBeenCalledWith(expect.any(String), RUN_ID, 'artifact-1')
        expect(posthog.capture).toHaveBeenCalledWith(
            'artifact clicked',
            expect.objectContaining({
                wizard_run_id: RUN_ID,
                type: 'diff',
                source: 'artifacts_section',
            })
        )
        expect(JSON.stringify(jest.mocked(posthog.capture).mock.calls)).not.toContain('diff content')
    })

    it('reuses downloaded diff content when the same artifact is reopened', async () => {
        mockLoadWizardRunArtifacts.mockResolvedValue([gitDiffArtifact])
        logic.actions.selectRun(makeRun())
        await expectLogic(logic).toFinishAllListeners()

        logic.actions.openRunDiff(gitDiffArtifact)
        await expectLogic(logic).toFinishAllListeners()
        expect(mockLoadWizardRunArtifactContent).toHaveBeenCalledTimes(1)

        logic.actions.closeRunDiff()
        logic.actions.openRunDiff(gitDiffArtifact)

        await expectLogic(logic).toFinishAllListeners().toMatchValues({
            selectedRunDiffContent: 'diff content',
        })
        expect(mockLoadWizardRunArtifactContent).toHaveBeenCalledTimes(1)
    })

    it('fetches artifacts once more when a poll reveals the run finished', async () => {
        logic.actions.selectRun(makeRun())
        await expectLogic(logic).toFinishAllListeners()

        mockWizardRunsRetrieve.mockResolvedValue({ ...makeRun(), status: 'completed', stage: null })

        logic.actions.loadRunDetails({ runId: RUN_ID })
        await expectLogic(logic).toFinishAllListeners()

        expect(mockLoadWizardRunArtifacts).toHaveBeenCalledTimes(2)

        await expectLogic(logic).toFinishAllListeners()
        logic.actions.loadRunDetails({ runId: RUN_ID })
        await expectLogic(logic).toFinishAllListeners()
        expect(mockLoadWizardRunArtifacts).toHaveBeenCalledTimes(2)
        expect(
            jest.mocked(posthog.capture).mock.calls.filter(([event]) => event === 'wizard run detail dialog opened')
        ).toHaveLength(1)
    })

    it('does not download a diff that is too large to render', async () => {
        const largeArtifact = { ...gitDiffArtifact, size_bytes: 2 * 1024 * 1024 + 1 }

        logic.actions.openRunDiff(largeArtifact)
        await expectLogic(logic).toFinishAllListeners()

        expect(mockLoadWizardRunArtifactContent).not.toHaveBeenCalled()
    })

    it('asks for confirmation before canceling a run', async () => {
        const openDialog = jest.spyOn(LemonDialog, 'open').mockReturnValue(undefined)

        logic.actions.cancelRun(makeRun())
        await expectLogic(logic).toFinishAllListeners()

        expect(openDialog).toHaveBeenCalledWith(
            expect.objectContaining({
                title: 'Cancel Wizard run?',
                primaryButton: expect.objectContaining({ children: 'Cancel run', status: 'danger' }),
            })
        )
        expect(posthog.capture).not.toHaveBeenCalledWith('wizard run cancel requested', expect.anything())
    })

    it.each([true, false])('tracks the confirmed cancellation outcome: %s', async (succeeded) => {
        jest.spyOn(console, 'error').mockImplementation()
        if (succeeded) {
            jest.mocked(wizardRunsPartialUpdate).mockResolvedValue({ ...makeRun(), status: 'cancelled' })
        } else {
            jest.mocked(wizardRunsPartialUpdate).mockRejectedValue(new ApiError('private response content', 503))
        }

        logic.actions.cancelRunRequest({ runId: RUN_ID })
        await expectLogic(logic).toFinishAllListeners()

        const events = jest
            .mocked(posthog.capture)
            .mock.calls.filter(([event]) => event.startsWith('wizard run cancel'))
        expect(events.map(([event]) => event)).toEqual([
            'wizard run cancel requested',
            succeeded ? 'wizard run cancel succeeded' : 'wizard run cancel failed',
        ])
        expect(events[1][1]).toEqual(expect.objectContaining({ wizard_run_id: RUN_ID }))
        if (!succeeded) {
            expect(events[1][1]).toEqual(expect.objectContaining({ http_status: 503 }))
        }
        expect(JSON.stringify(events)).not.toContain('private response content')
        expect(posthog.capture).not.toHaveBeenCalledWith('setup wizard finished', expect.anything())
    })

    it('prefers a newer run summary over stale cached details', async () => {
        logic.actions.selectRun(makeRun())
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ selectedRun: expect.objectContaining({ status: 'running' }) })

        // Reopen after the run finished while the drawer was closed: the table summary is newer
        // than the details still cached from the previous session, and the refresh has not landed.
        mockWizardRunsRetrieve.mockReturnValue(new Promise(() => {}))
        logic.actions.selectRun({
            ...makeRun(),
            status: 'completed',
            updated_at: '2026-08-26T10:05:00Z',
            finished_at: '2026-08-26T10:05:00Z',
        })

        await expectLogic(logic).toMatchValues({
            selectedRun: expect.objectContaining({ status: 'completed' }),
        })
    })

    it('records an artifact load failure and clears it on a successful retry', async () => {
        mockLoadWizardRunArtifacts.mockRejectedValueOnce(new Error('network down'))
        logic.actions.selectRun(makeRun())
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ runArtifactsError: expect.any(String) })

        mockLoadWizardRunArtifacts.mockResolvedValue([])
        logic.actions.refreshSelectedRun()
        await expectLogic(logic).toFinishAllListeners().toMatchValues({ runArtifactsError: null })
    })

    it('keeps resolved artifact state visible during a refresh', async () => {
        logic.actions.selectRun(makeRun())
        await expectLogic(logic).toFinishAllListeners()

        mockLoadWizardRunArtifacts.mockReturnValue(new Promise(() => {}))
        logic.actions.refreshSelectedRun()

        await expectLogic(logic).toMatchValues({
            runArtifactsLoading: true,
            selectedRunArtifactsInitialLoading: false,
        })
    })

    it('sends the chosen project of a waiting run, then shows what the run holds', async () => {
        const waiting = { ...makeRun(), created_by_id: MOCK_DEFAULT_USER.id, project_selection: pendingSelection() }
        mockWizardRunsRetrieve.mockResolvedValue(waiting)
        logic.actions.selectRun(waiting)
        await expectLogic(logic)
            .toFinishAllListeners()
            .toMatchValues({ pendingProjectSelection: waiting.project_selection, projectChoice: 'apps/web' })

        const answered = {
            ...waiting,
            project_selection: { ...pendingSelection(), selected_project: 'apps/api', expires_at: null },
        }
        mockAnswerProjectSelection.mockResolvedValue(answered)
        mockWizardRunsRetrieve.mockResolvedValue(answered)
        logic.actions.chooseProject('apps/api')
        logic.actions.submitProjectChoice()
        await expectLogic(logic).toFinishAllListeners()

        expect(mockAnswerProjectSelection).toHaveBeenCalledWith(expect.any(String), RUN_ID, { project: 'apps/api' })
        await expectLogic(logic).toMatchValues({
            pendingProjectSelection: null,
            projectChoice: null,
            projectAnswerError: null,
        })
    })

    it('offers no project to pick on a run that someone else started', async () => {
        const waiting = { ...makeRun(), project_selection: pendingSelection() }
        mockWizardRunsRetrieve.mockResolvedValue(waiting)
        logic.actions.selectRun(waiting)

        await expectLogic(logic).toFinishAllListeners().toMatchValues({ pendingProjectSelection: null })
    })

    it('tells the person when the run stopped waiting before the answer arrived', async () => {
        const waiting = { ...makeRun(), created_by_id: MOCK_DEFAULT_USER.id, project_selection: pendingSelection() }
        mockWizardRunsRetrieve.mockResolvedValue(waiting)
        logic.actions.selectRun(waiting)
        await expectLogic(logic).toFinishAllListeners()

        mockAnswerProjectSelection.mockRejectedValue(new ApiError('Conflict', 409))
        mockWizardRunsRetrieve.mockResolvedValue({
            ...waiting,
            project_selection: { ...pendingSelection(), selected_project: 'apps/web', expires_at: null },
        })
        logic.actions.submitProjectChoice()
        await expectLogic(logic).toFinishAllListeners()

        await expectLogic(logic).toMatchValues({
            pendingProjectSelection: null,
            projectAnswerError: 'The run is no longer waiting for a project.',
        })
    })
})
