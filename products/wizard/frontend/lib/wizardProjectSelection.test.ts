import type { WizardRunApi, WizardRunProjectOptionApi, WizardRunProjectSelectionApi } from '../generated/api.schemas'
import {
    wizardExcludedProjects,
    wizardPickableProjects,
    wizardProjectHints,
    wizardProjectSelectionInitialChoice,
    wizardRunNothingToSetUp,
    wizardRunPendingProjectSelection,
} from './wizardProjectSelection'

function option(path: string, overrides: Partial<WizardRunProjectOptionApi> = {}): WizardRunProjectOptionApi {
    return {
        path,
        framework: 'nextjs',
        framework_name: 'Next.js',
        eligible: true,
        pickable: false,
        exclusion_reason: null,
        exclusion_label: null,
        is_main_app: false,
        is_run_project: false,
        ...overrides,
    }
}

const ROOT = option('.', {
    framework: null,
    framework_name: null,
    eligible: false,
    exclusion_reason: 'workspace-root',
    exclusion_label: 'The workspace root',
    is_run_project: true,
})
const GUESSED = option('apps/worker', {
    eligible: false,
    pickable: true,
    exclusion_reason: 'not-checked',
    exclusion_label: 'Not checked',
})
const DOCS = option('apps/docs', {
    eligible: false,
    exclusion_reason: 'has-posthog',
    exclusion_label: 'PostHog is already installed',
})

function selection(overrides: Partial<WizardRunProjectSelectionApi> = {}): WizardRunProjectSelectionApi {
    return {
        program_id: 'posthog-integration',
        projects: [DOCS, GUESSED, option('apps/api'), option('apps/web', { is_main_app: true }), ROOT],
        default_project: 'apps/web',
        selected_project: null,
        picked_by: null,
        expires_at: '2026-08-26T10:05:00Z',
        nothing_to_set_up_reason: null,
        nothing_to_set_up_message: null,
        ...overrides,
    }
}

function run(overrides: Partial<WizardRunApi>): WizardRunApi {
    return { status: 'running', project_selection: selection(), ...overrides } as WizardRunApi
}

describe('wizardProjectSelection', () => {
    test("lists the rows in the wizard's order and opens on the main app", () => {
        expect(wizardPickableProjects(selection()).map((project) => project.path)).toEqual([
            '.',
            'apps/web',
            'apps/api',
            'apps/worker',
        ])
        expect(wizardExcludedProjects(selection()).map((project) => project.path)).toEqual(['apps/docs'])
        expect(wizardProjectSelectionInitialChoice(selection())).toBe('apps/web')
    })

    test('opens on the start folder when the program runs in no project', () => {
        expect(wizardProjectSelectionInitialChoice(selection({ projects: [DOCS, ROOT], default_project: '.' }))).toBe(
            '.'
        )
    })

    test("words a row as the wizard's picker does", () => {
        expect(wizardProjectHints(ROOT)).toBe('The workspace root · Where the run started')
        expect(wizardProjectHints(option('.', { is_run_project: true }))).toBe(
            'Repository root · Next.js · Where the run started'
        )
        expect(wizardProjectHints(option('apps/web', { is_main_app: true }))).toBe('Next.js · Main app')
    })

    test.each([
        ['a running run with an expiry', {}, true],
        ['a run whose project is settled', { project_selection: selection({ expires_at: null }) }, false],
        ['a finished run', { status: 'cancelled' as const }, false],
        ['a run that asked nothing', { project_selection: null }, false],
    ])('%s waits for a pick: %s', (_label, overrides, waits) => {
        expect(wizardRunPendingProjectSelection(run(overrides)) !== null).toBe(waits)
    })

    test.each([
        [
            'a completed run with no project',
            {
                status: 'completed' as const,
                project_selection: selection({ expires_at: null, nothing_to_set_up_message: 'Only a library here.' }),
            },
            'Only a library here.',
        ],
        [
            'a completed run that worked in a project',
            {
                status: 'completed' as const,
                project_selection: selection({ expires_at: null, selected_project: 'apps/web' }),
            },
            null,
        ],
        ['a completed run that asked nothing', { status: 'completed' as const, project_selection: null }, null],
        ['a run that still waits', {}, null],
    ])('%s has nothing to set up: %s', (_label, overrides, expected) => {
        expect(wizardRunNothingToSetUp(run(overrides))).toBe(expected)
    })
})
