import { MOCK_DEFAULT_ORGANIZATION, MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic as enabledFeatureFlagsLogic } from 'lib/logic/featureFlagLogic'
import { organizationLogic } from 'scenes/organizationLogic'
import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { FeatureFlagType } from '~/types'

import { NEW_FLAG, featureFlagLogic } from './featureFlagLogic'
import FeatureFlagProjects from './FeatureFlagProjects'

const BULK_COPY_LINK_TEXT = 'bulk copy in the feature flags list'

const renderWithState = ({
    teams,
    flag,
    environmentOfFirstProject = false,
}: {
    teams: number
    flag?: Partial<FeatureFlagType>
    environmentOfFirstProject?: boolean
}): void => {
    teamLogic.mount()
    teamLogic.actions.loadCurrentTeamSuccess(MOCK_DEFAULT_TEAM)
    organizationLogic.mount()
    organizationLogic.actions.loadCurrentOrganizationSuccess({
        ...MOCK_DEFAULT_ORGANIZATION,
        teams: Array.from({ length: teams }, (_, index) => ({
            ...MOCK_DEFAULT_TEAM,
            id: MOCK_DEFAULT_TEAM.id + index,
            // The last team is a second environment of the first project when asked.
            project_id:
                environmentOfFirstProject && index === teams - 1 ? MOCK_DEFAULT_TEAM.id : MOCK_DEFAULT_TEAM.id + index,
            name: `Project ${index + 1}`,
        })),
    })
    featureFlagLogic.mount()
    featureFlagLogic.actions.loadFeatureFlagSuccess({
        ...NEW_FLAG,
        id: null,
        key: 'test-flag',
        ...flag,
    } as FeatureFlagType)

    render(<FeatureFlagProjects />)
}

describe('<FeatureFlagProjects />', () => {
    beforeEach(() => {
        useMocks({
            get: {
                '/api/organizations/:organization_id/feature_flags/:feature_flag_key': () => [200, []],
            },
        })
        initKeaTests()
    })

    afterEach(cleanup)

    it('links to bulk copy in the flags list when the copy section renders', () => {
        renderWithState({ teams: 2 })

        expect(screen.getByText('Feature flag copy')).toBeInTheDocument()
        const link = screen.getByText(BULK_COPY_LINK_TEXT).closest('a')
        expect(link).not.toBeNull()
        // Link prefixes the current project path, so assert on the target itself
        expect(link?.getAttribute('href')).toMatch(/\/feature-flags\?tab=projects$/)
    })

    it('does not render the bulk copy link in a single-project organization', () => {
        renderWithState({ teams: 1 })

        expect(screen.queryByText('Feature flag copy')).not.toBeInTheDocument()
        expect(screen.queryByText(BULK_COPY_LINK_TEXT)).not.toBeInTheDocument()
    })

    it('lets the user select only main environments that have the flag, and deletes in the selected ones', async () => {
        let requestBody: Record<string, any> | null = null
        const flagRow = (teamId: number, flagId: number | null): Record<string, any> => ({
            team_id: teamId,
            flag_id: flagId,
            created_by: null,
            created_at: null,
            filters: {},
            active: true,
        })
        useMocks({
            get: {
                '/api/organizations/:organization_id/feature_flags/:feature_flag_key': () => [
                    200,
                    [
                        flagRow(MOCK_DEFAULT_TEAM.id, 1),
                        flagRow(MOCK_DEFAULT_TEAM.id + 1, 2),
                        flagRow(MOCK_DEFAULT_TEAM.id + 2, null),
                        flagRow(MOCK_DEFAULT_TEAM.id + 3, 4),
                    ],
                ],
            },
            post: {
                '/api/organizations/:organization_id/feature_flags/delete_in_projects': async ({ request }) => {
                    requestBody = (await request.json()) as Record<string, any>
                    return [200, { deleted: [], failed: [] }]
                },
            },
        })
        enabledFeatureFlagsLogic.mount()
        enabledFeatureFlagsLogic.actions.setFeatureFlags([FEATURE_FLAGS.FEATURE_FLAG_DELETE_IN_PROJECTS], {
            [FEATURE_FLAGS.FEATURE_FLAG_DELETE_IN_PROJECTS]: true,
        })
        renderWithState({ teams: 4, environmentOfFirstProject: true })

        expect(await screen.findByLabelText('Select Project 1')).toBeEnabled()
        expect(screen.getByLabelText('Select Project 2')).toBeEnabled()
        expect(screen.getByLabelText('Select Project 3')).toBeDisabled()
        expect(screen.getByLabelText('Select Project 4')).toBeDisabled()

        await userEvent.click(screen.getByLabelText('Select Project 1'))
        await userEvent.click(screen.getByLabelText('Select Project 2'))
        await userEvent.click(screen.getByText('Delete in selected projects'))
        await userEvent.click(await screen.findByText('Delete'))

        await waitFor(() => expect(requestBody?.project_ids).toEqual([MOCK_DEFAULT_TEAM.id, MOCK_DEFAULT_TEAM.id + 1]))
    })

    it('does not render the bulk copy link when the flag cannot be edited', () => {
        renderWithState({ teams: 2, flag: { can_edit: false } })

        expect(screen.queryByText('Feature flag copy')).not.toBeInTheDocument()
        expect(screen.queryByText(BULK_COPY_LINK_TEXT)).not.toBeInTheDocument()
    })
})
