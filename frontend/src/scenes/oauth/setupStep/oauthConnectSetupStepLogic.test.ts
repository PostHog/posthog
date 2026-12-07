import { MOCK_DEFAULT_USER, MOCK_ORGANIZATION_ID, MOCK_TEAM_ID } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { TeamBasicType } from '~/types'

import type { SetupProject } from '../consentSetupProject'
import { type OAuthAuthorizationFormValues, oauthAuthorizeLogic } from '../oauthAuthorizeLogic'
import { oauthConnectSetupStepLogic } from './oauthConnectSetupStepLogic'

const OTHER_ORGANIZATION = { ...MOCK_DEFAULT_USER.organizations[0], id: 'other-organization', name: 'Other org' }
const CURRENT_PROJECT = { id: MOCK_TEAM_ID, name: 'Current project', organization: MOCK_ORGANIZATION_ID }
const OTHER_PROJECT = { id: 4321, name: 'Other project', organization: OTHER_ORGANIZATION.id }
const CURRENT_SETUP_PROJECT: SetupProject = { id: MOCK_TEAM_ID, name: 'Current project', organizationName: 'MockHog' }

describe('oauthConnectSetupStepLogic', () => {
    let logic: ReturnType<typeof oauthConnectSetupStepLogic.build>

    beforeEach(() => {
        useMocks({
            get: { '/api/users/@me/': MOCK_DEFAULT_USER },
            post: { '/oauth/authorize/': () => [200, {}] },
        })
        initKeaTests()
        userLogic.mount()
        logic = oauthConnectSetupStepLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
    })

    it.each([
        { name: 'skipping from the list of options', leave: () => logic.actions.skip(), exit: 'skip' },
        {
            name: 'continuing from the pull request option',
            leave: () => {
                logic.actions.selectOption('github')
                logic.actions.continueToClient()
            },
            exit: 'github',
        },
    ])('records $exit as the exit after $name', async ({ leave, exit }) => {
        await expectLogic(logic, leave).toFinishAllListeners()

        expect(oauthAuthorizeLogic.values.setupStepExit).toBe(exit)
    })

    it.each<{ grant: string; selection: Partial<OAuthAuthorizationFormValues>; setupProject: SetupProject | null }>([
        {
            grant: 'one project in another organization',
            selection: { access_type: 'teams', scoped_teams: [OTHER_PROJECT.id] },
            setupProject: { id: OTHER_PROJECT.id, name: 'Other project', organizationName: 'Other org' },
        },
        {
            grant: 'two projects',
            selection: { access_type: 'teams', scoped_teams: [CURRENT_PROJECT.id, OTHER_PROJECT.id] },
            setupProject: null,
        },
        { grant: 'all projects', selection: { access_type: 'all' }, setupProject: CURRENT_SETUP_PROJECT },
        {
            grant: "the current project's organization",
            selection: { access_type: 'organizations', scoped_organizations: [MOCK_ORGANIZATION_ID] },
            setupProject: CURRENT_SETUP_PROJECT,
        },
        {
            grant: 'another organization only',
            selection: { access_type: 'organizations', scoped_organizations: [OTHER_ORGANIZATION.id] },
            setupProject: null,
        },
    ])('sets up GitHub in the granted project after a grant of $grant', ({ selection, setupProject }) => {
        userLogic.actions.loadUserSuccess({
            ...MOCK_DEFAULT_USER,
            organizations: [...MOCK_DEFAULT_USER.organizations, OTHER_ORGANIZATION],
        })
        oauthAuthorizeLogic.actions.loadAllTeamsSuccess([CURRENT_PROJECT, OTHER_PROJECT] as TeamBasicType[])
        oauthAuthorizeLogic.actions.setOauthAuthorizationValues({
            scoped_teams: [],
            scoped_organizations: [],
            ...selection,
        })

        expect(logic.values.setupProject).toEqual(setupProject)
    })
})
