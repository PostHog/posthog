import type { WizardRunApi, WizardRunAppOptionApi, WizardRunAppSelectionApi } from '../generated/api.schemas'
import {
    wizardExcludedApps,
    wizardPickableApps,
    wizardAppHints,
    wizardAppSelectionInitialChoice,
    wizardRunNothingToSetUp,
    wizardRunPendingAppSelection,
} from './wizardAppSelection'

function option(path: string, overrides: Partial<WizardRunAppOptionApi> = {}): WizardRunAppOptionApi {
    return {
        path,
        framework: 'nextjs',
        framework_name: 'Next.js',
        eligible: true,
        pickable: false,
        exclusion_reason: null,
        exclusion_label: null,
        is_main_app: false,
        is_run_app: false,
        ...overrides,
    }
}

const ROOT = option('.', {
    framework: null,
    framework_name: null,
    eligible: false,
    exclusion_reason: 'workspace-root',
    exclusion_label: 'The workspace root',
    is_run_app: true,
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

function selection(overrides: Partial<WizardRunAppSelectionApi> = {}): WizardRunAppSelectionApi {
    return {
        program_id: 'posthog-integration',
        apps: [DOCS, GUESSED, option('apps/api'), option('apps/web', { is_main_app: true }), ROOT],
        default_app: 'apps/web',
        selected_app: null,
        picked_by: null,
        expires_at: '2026-08-26T10:05:00Z',
        nothing_to_set_up_reason: null,
        nothing_to_set_up_message: null,
        ...overrides,
    }
}

function run(overrides: Partial<WizardRunApi>): WizardRunApi {
    return { status: 'running', app_selection: selection(), ...overrides } as WizardRunApi
}

describe('wizardAppSelection', () => {
    test("lists the rows in the wizard's order and opens on the main app", () => {
        expect(wizardPickableApps(selection()).map((app) => app.path)).toEqual([
            '.',
            'apps/web',
            'apps/api',
            'apps/worker',
        ])
        expect(wizardExcludedApps(selection()).map((app) => app.path)).toEqual(['apps/docs'])
        expect(wizardAppSelectionInitialChoice(selection())).toBe('apps/web')
    })

    test('opens on the start folder when the program runs in no app', () => {
        expect(wizardAppSelectionInitialChoice(selection({ apps: [DOCS, ROOT], default_app: '.' }))).toBe('.')
    })

    test("words a row as the wizard's picker does", () => {
        expect(wizardAppHints(ROOT)).toBe('The workspace root · Where the run started')
        expect(wizardAppHints(option('.', { is_run_app: true }))).toBe(
            'Repository root · Next.js · Where the run started'
        )
        expect(wizardAppHints(option('apps/web', { is_main_app: true }))).toBe('Next.js · Main app')
    })

    test.each([
        ['a running run with an expiry', {}, true],
        ['a run whose app is settled', { app_selection: selection({ expires_at: null }) }, false],
        ['a finished run', { status: 'cancelled' as const }, false],
        ['a run that asked nothing', { app_selection: null }, false],
    ])('%s waits for a pick: %s', (_label, overrides, waits) => {
        expect(wizardRunPendingAppSelection(run(overrides)) !== null).toBe(waits)
    })

    test.each([
        [
            'a completed run with no app',
            {
                status: 'completed' as const,
                app_selection: selection({ expires_at: null, nothing_to_set_up_message: 'Only a library here.' }),
            },
            'Only a library here.',
        ],
        [
            'a completed run that worked in an app',
            {
                status: 'completed' as const,
                app_selection: selection({ expires_at: null, selected_app: 'apps/web' }),
            },
            null,
        ],
        ['a completed run that asked nothing', { status: 'completed' as const, app_selection: null }, null],
        ['a run that still waits', {}, null],
    ])('%s has nothing to set up: %s', (_label, overrides, expected) => {
        expect(wizardRunNothingToSetUp(run(overrides))).toBe(expected)
    })
})
