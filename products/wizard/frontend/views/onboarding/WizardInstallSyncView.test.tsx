import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import type { WizardRunApi, WizardRunProjectSelectionApi } from '../../generated/api.schemas'
import { WizardInstallSyncView } from './WizardInstallSyncView'

const selection: WizardRunProjectSelectionApi = {
    program_id: 'posthog-integration',
    projects: [],
    default_project: 'apps/web',
    selected_project: null,
    picked_by: null,
    expires_at: '2026-09-23T10:05:00Z',
    nothing_to_set_up_reason: null,
    nothing_to_set_up_message: null,
}

function run(overrides: Partial<WizardRunApi>): WizardRunApi {
    return {
        id: '00000000-0000-4000-8000-000000000001',
        team_id: 1,
        created_by_id: 1,
        created_by: null,
        environment: 'cloud',
        workspace: { type: 'git_repository', repository: 'posthog/example' },
        program: {
            id: 'posthog-integration',
            name: 'PostHog integration',
            description: 'Set up PostHog',
            wizard_version: '3.1.0',
            command: [],
            tags: [],
            required_programs: [],
            supported_environments: ['cloud'],
        },
        status: 'running',
        stage: 'selecting_project',
        error_code: null,
        error_message: null,
        created_at: '2026-09-23T10:00:00Z',
        updated_at: '2026-09-23T10:02:00Z',
        started_at: '2026-09-23T10:00:30Z',
        finished_at: null,
        deadline_at: null,
        project_selection: null,
        ...overrides,
    } as WizardRunApi
}

describe('WizardInstallSyncView', () => {
    afterEach(cleanup)

    it('offers to choose a project while the run waits for one', () => {
        const onChooseProject = jest.fn()
        render(
            <WizardInstallSyncView
                run={run({ project_selection: selection })}
                tasks={[]}
                now={Date.parse('2026-09-23T10:03:00Z')}
                onChooseProject={onChooseProject}
            />
        )

        fireEvent.click(screen.getByText('Choose a project'))

        expect(onChooseProject).toHaveBeenCalledTimes(1)
    })

    it('offers nothing once the project is settled', () => {
        render(
            <WizardInstallSyncView
                run={run({ project_selection: { ...selection, expires_at: null, selected_project: 'apps/web' } })}
                tasks={[]}
                now={Date.parse('2026-09-23T10:03:00Z')}
                onChooseProject={jest.fn()}
            />
        )

        expect(screen.queryByText('Choose a project')).not.toBeInTheDocument()
    })
})
