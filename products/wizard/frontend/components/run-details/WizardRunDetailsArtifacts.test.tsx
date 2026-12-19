import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'

import { initKeaTests } from '~/test/init'

import type { WizardRunApi, WizardRunArtifactApi } from '../../generated/api.schemas'
import { WizardRunDetailsArtifacts } from './WizardRunDetailsArtifacts'

const run = {
    id: 'run-1',
    team_id: 1,
    status: 'completed',
    program: { id: 'spend-audit', name: 'Spend audit' },
} as unknown as WizardRunApi

const notebook: WizardRunArtifactApi = {
    id: 'artifact-notebook',
    team_id: 1,
    run_id: run.id,
    artifact_type: 'notebook',
    short_id: 'abc123XYZ',
    dashboard_ids: [4, 5],
    insight_ids: [9],
    created_at: '2026-09-23T10:03:00Z',
}

const projection: WizardRunArtifactApi = {
    id: 'artifact-projection',
    team_id: 1,
    run_id: run.id,
    artifact_type: 'spend_projection',
    currency: 'USD',
    baseline_monthly: 1200,
    saving_monthly: { low: 180, high: 240 },
    items: [],
    priced_at: '2026-09-23T10:03:00Z',
    created_at: '2026-09-23T10:03:00Z',
}

describe('WizardRunDetailsArtifacts', () => {
    beforeEach(() => {
        initKeaTests()
    })

    afterEach(() => {
        cleanup()
    })

    it('links the notebook and summarizes the projection of a spend audit', () => {
        render(
            <Provider>
                <WizardRunDetailsArtifacts
                    run={run}
                    artifacts={[notebook, projection]}
                    error={null}
                    loading={false}
                    onOpenDiff={() => {}}
                    onArtifactClick={() => {}}
                    onRetry={() => {}}
                />
            </Provider>
        )

        expect(screen.getByText('Notebook').closest('a')).toHaveAttribute('href', expect.stringContaining('abc123XYZ'))
        expect(screen.getByText('2 dashboards and 1 insight')).toBeInTheDocument()
        expect(screen.getByText('Save about $180 to $240 a month')).toBeInTheDocument()
    })

    it.each([
        ['no savings', { low: 0, high: 0 }, 'No savings found'],
        ['one number', { low: 50, high: 50 }, 'Save about $50 a month'],
    ])('words the projection for %s', (_name, saving_monthly, expected) => {
        render(
            <Provider>
                <WizardRunDetailsArtifacts
                    run={run}
                    artifacts={[{ ...projection, saving_monthly }]}
                    error={null}
                    loading={false}
                    onOpenDiff={() => {}}
                    onArtifactClick={() => {}}
                    onRetry={() => {}}
                />
            </Provider>
        )

        expect(screen.getByText(expected)).toBeInTheDocument()
    })
})
