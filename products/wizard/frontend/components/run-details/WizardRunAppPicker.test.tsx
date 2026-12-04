import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { Provider } from 'kea'

import { initKeaTests } from '~/test/init'

import type { WizardRunAppOptionApi, WizardRunAppSelectionApi } from '../../generated/api.schemas'
import { WizardRunAppPicker } from './WizardRunAppPicker'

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

describe('WizardRunAppPicker', () => {
    afterEach(cleanup)

    it('offers the start folder first and every row a run can end in, and folds away the rest', () => {
        initKeaTests()
        const onSubmit = jest.fn()
        render(
            <Provider>
                <WizardRunAppPicker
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

    it('shows the first 8 apps and the rest on request, keeping the chosen one in view', () => {
        initKeaTests()
        const many = selection({
            apps: [ROOT, ...Array.from({ length: 11 }, (_, index) => option(`apps/app-${index}`))],
            default_app: 'apps/app-0',
        })
        const renderPicker = (choice: string): void => {
            cleanup()
            render(
                <Provider>
                    <WizardRunAppPicker
                        selection={many}
                        choice={choice}
                        error={null}
                        submitting={false}
                        onChoose={jest.fn()}
                        onSubmit={jest.fn()}
                    />
                </Provider>
            )
        }

        renderPicker('apps/app-0')
        expect(screen.getAllByRole('radio')).toHaveLength(8)
        fireEvent.click(screen.getByText('Show 4 more apps'))
        expect(screen.getAllByRole('radio')).toHaveLength(12)

        renderPicker('apps/app-10')
        expect(screen.getAllByRole('radio')).toHaveLength(9)
        expect(screen.getByLabelText('./apps/app-10', { selector: '[role="radio"]' })).toBeChecked()
        expect(screen.getByText('Show 3 more apps')).toBeInTheDocument()
    })

    it('keeps a main app the program cannot run in on screen, greyed and not pickable', () => {
        initKeaTests()
        const mainApp = option('apps/app', {
            eligible: false,
            is_main_app: true,
            exclusion_reason: 'has-posthog',
            exclusion_label: 'PostHog is already installed',
        })
        render(
            <Provider>
                <WizardRunAppPicker
                    selection={selection({
                        apps: [ROOT, mainApp, option('apps/web')],
                        default_app: 'apps/web',
                    })}
                    choice="apps/web"
                    error={null}
                    submitting={false}
                    onChoose={jest.fn()}
                    onSubmit={jest.fn()}
                />
            </Provider>
        )

        const radios = screen.getAllByRole('radio')
        expect(radios).toHaveLength(3)
        expect(screen.getByLabelText('./apps/app', { selector: '[role="radio"]' })).toHaveAttribute(
            'aria-disabled',
            'true'
        )
        expect(screen.getByText('Next.js · Main app · PostHog is already installed')).toBeInTheDocument()
        expect(screen.queryByText(/Not available for this program/)).not.toBeInTheDocument()
    })
})
