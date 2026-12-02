import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'

import { initKeaTests } from '~/test/init'

import type { WizardRunProjectOptionApi, WizardRunProjectSelectionApi } from '../../generated/api.schemas'
import { WizardRunProjectPicker } from './WizardRunProjectPicker'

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

describe('WizardRunProjectPicker', () => {
    afterEach(cleanup)

    it('offers the start folder first and every row a run can end in, and folds away the rest', () => {
        initKeaTests()
        const onSubmit = jest.fn()
        render(
            <Provider>
                <WizardRunProjectPicker
                    selection={selection()}
                    choice="apps/web"
                    error={null}
                    submitting={false}
                    onChoose={jest.fn()}
                    onSubmit={onSubmit}
                />
            </Provider>
        )

        expect(
            screen.getAllByRole('radio').map((radio) => radio.getAttribute('aria-labelledby') ?? radio.id)
        ).toHaveLength(4)
        expect(screen.getByLabelText('./', { selector: '[role="radio"]' })).not.toBeChecked()
        expect(screen.getByLabelText('./apps/web', { selector: '[role="radio"]' })).toBeChecked()
        expect(screen.getByLabelText('./apps/worker', { selector: '[role="radio"]' })).toBeInTheDocument()
        expect(screen.getByText(/it will default to/)).toHaveTextContent('./apps/web')
        expect(screen.getByText('Next.js · Main app')).toBeInTheDocument()
        expect(screen.getByText('The workspace root · Where the run started')).toBeInTheDocument()

        expect(screen.queryByText(/PostHog is already installed/)).not.toBeInTheDocument()
        fireEvent.click(screen.getByText('Not available for this program (1)'))
        expect(screen.getByText(/PostHog is already installed/)).toBeInTheDocument()

        fireEvent.click(screen.getByText('Continue with ./apps/web'))

        expect(onSubmit).toHaveBeenCalledTimes(1)
    })
})
