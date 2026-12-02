import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, render, screen } from '@testing-library/react'
import { Provider } from 'kea'

import { organizationLogic } from 'scenes/organizationLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { FeatureFlagType } from '~/types'

import { featureFlagDeleteInProjectsLogic } from './featureFlagDeleteInProjectsLogic'
import { FeatureFlagDeleteInProjectsResultModal } from './FeatureFlagDeleteInProjectsResultModal'
import { NEW_FLAG, featureFlagLogic } from './featureFlagLogic'

const FLAG_ID = 7
const OTHER_PROJECT_ID = MOCK_DEFAULT_TEAM.id + 1

describe('FeatureFlagDeleteInProjectsResultModal', () => {
    let logic: ReturnType<typeof featureFlagDeleteInProjectsLogic.build>

    beforeEach(() => {
        useMocks({
            get: {
                '/api/organizations/:organization_id/feature_flags/:feature_flag_key': () => [200, []],
                '/api/projects/:team_id/feature_flags/:id/': () => [
                    200,
                    { ...NEW_FLAG, id: FLAG_ID, key: 'test-flag' },
                ],
            },
            patch: {
                '/api/projects/:team_id/feature_flags/:id/': () => [200, { ...NEW_FLAG, id: FLAG_ID, deleted: true }],
            },
        })
        initKeaTests()
        organizationLogic.mount()
        organizationLogic.actions.loadCurrentOrganizationSuccess({
            ...MOCK_DEFAULT_ORGANIZATION,
            teams: [
                { ...MOCK_DEFAULT_TEAM, name: 'Web app' },
                { ...MOCK_DEFAULT_TEAM, id: OTHER_PROJECT_ID, project_id: OTHER_PROJECT_ID, name: 'Mobile app' },
            ],
        })
        featureFlagLogic({ id: FLAG_ID }).mount()
        featureFlagLogic({ id: FLAG_ID }).actions.loadFeatureFlagSuccess({
            ...NEW_FLAG,
            id: FLAG_ID,
            key: 'test-flag',
        } as FeatureFlagType)
        logic = featureFlagDeleteInProjectsLogic({ id: FLAG_ID })
        logic.mount()
    })

    afterEach(() => {
        cleanup()
        logic.unmount()
    })

    function renderModal(): void {
        render(
            <Provider>
                <FeatureFlagDeleteInProjectsResultModal id={FLAG_ID} />
            </Provider>
        )
    }

    it('names each project the flag was not deleted in with its reason, and closes with Done', () => {
        logic.actions.deleteInProjectsSuccess({
            deleted: [{ project_id: OTHER_PROJECT_ID, flag_id: 1000 }],
            failed: [{ project_id: MOCK_DEFAULT_TEAM.id, error_message: 'A running experiment uses this flag.' }],
        })
        renderModal()

        expect(screen.getByText('Deleted in 1 project')).toBeInTheDocument()
        expect(screen.getByText('Mobile app')).toBeInTheDocument()
        expect(screen.getByText('Not deleted in 1 project')).toBeInTheDocument()
        expect(screen.getByText('Web app:')).toBeInTheDocument()
        expect(screen.getByText(/A running experiment uses this flag\./)).toBeInTheDocument()
        expect(screen.getByRole('button', { name: 'Done' })).toBeInTheDocument()
    })

    it('offers to go to the flags list when it deleted the open flag', () => {
        logic.actions.deleteInProjectsSuccess({
            deleted: [{ project_id: MOCK_DEFAULT_TEAM.id, flag_id: FLAG_ID }],
            failed: [],
        })
        renderModal()

        expect(screen.getByRole('button', { name: 'Go to feature flags' })).toBeInTheDocument()
    })
})
