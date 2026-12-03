import { MOCK_DEFAULT_TEAM } from 'lib/api.mock'

import '@testing-library/jest-dom'

import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { router } from 'kea-router'

import { LemonDialog } from '@posthog/lemon-ui'

import api, { ApiConfig } from 'lib/api'
import { ApiError } from 'lib/api-error'
import { OrganizationMembershipLevel } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'

import { ProjectSecretAPIKeyApi } from '~/generated/core/api.schemas'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { ProjectSecretAPIKeys } from './ProjectSecretAPIKeys'
import {
    EditingProjectKeyFormValues,
    MAX_PROJECT_API_KEYS_PER_PROJECT,
    projectSecretAPIKeysLogic,
} from './projectSecretAPIKeysLogic'

const createKeys = (count: number): ProjectSecretAPIKeyApi[] =>
    Array.from({ length: count }, (_, index) => ({
        id: String(index),
        label: `Key ${index}`,
        value: '',
        mask_value: null,
        created_at: '2026-01-01T00:00:00Z',
        created_by: {
            id: 1,
            uuid: 'test-user',
            first_name: 'Test',
            email: 'test@example.com',
            type: 'human',
            hedgehog_config: null,
        },
        last_used_at: null,
        last_rolled_at: null,
        scopes: ['endpoint:read'],
        ai_credential: null,
    }))

// An HTTP fake of the key endpoint per team ID. It accepts only the fields the API takes.
const useKeyEndpoint = (
    keysByTeam: Record<number, ProjectSecretAPIKeyApi[]>
): Record<number, ProjectSecretAPIKeyApi[]> => {
    useMocks({
        get: {
            '/api/projects/:team_id/project_secret_api_keys': ({ params }) => ({
                results: keysByTeam[Number(params.team_id)] ?? [],
            }),
        },
        post: {
            '/api/projects/:team_id/project_secret_api_keys': async ({ params, request }) => {
                const body = (await request.json()) as Record<string, unknown>
                if (Object.keys(body).sort().join() !== 'label,scopes') {
                    return [400, { attr: null, detail: `Unexpected fields: ${Object.keys(body).join(', ')}` }]
                }
                const key = {
                    ...createKeys(1)[0],
                    id: 'created',
                    label: body.label as string,
                    scopes: body.scopes as ProjectSecretAPIKeyApi['scopes'],
                }
                const teamId = Number(params.team_id)
                keysByTeam[teamId] = [...(keysByTeam[teamId] ?? []), key]
                return [201, key]
            },
        },
    })
    return keysByTeam
}

describe('<ProjectSecretAPIKeys />', () => {
    let logic: ReturnType<typeof projectSecretAPIKeysLogic.build>

    beforeEach(() => {
        initKeaTests()
        teamLogic.mount()
        teamLogic.actions.loadCurrentTeamSuccess({
            ...MOCK_DEFAULT_TEAM,
            effective_membership_level: OrganizationMembershipLevel.Admin,
        })
        logic = projectSecretAPIKeysLogic()
        logic.mount()
    })

    afterEach(() => {
        cleanup()
        logic.unmount()
        jest.restoreAllMocks()
    })

    it.each([
        { scopes: ['llm_gateway:read'], expectsConfirmation: true },
        { scopes: ['endpoint:read'], expectsConfirmation: false },
    ])(
        'asks to confirm a new key only when it has the AI gateway scope: $scopes',
        async ({ scopes, expectsConfirmation }) => {
            const create = jest.spyOn(api.projectSecretApiKeys, 'create').mockResolvedValue(createKeys(1)[0])
            const dialog = jest.spyOn(LemonDialog, 'open').mockImplementation(() => {})
            logic.actions.setEditingKeyId('new')
            logic.actions.setEditingKeyValues({
                label: 'Gateway',
                scopes: scopes as EditingProjectKeyFormValues['scopes'],
            })

            await logic.asyncActions.submitEditingKey()

            expect(dialog).toHaveBeenCalledTimes(expectsConfirmation ? 1 : 0)
            expect(create).toHaveBeenCalledTimes(expectsConfirmation ? 0 : 1)
            if (expectsConfirmation) {
                logic.actions.confirmGatewayScope()
                await logic.asyncActions.submitEditingKey()
                expect(create).toHaveBeenCalledWith(expect.objectContaining({ scopes: ['llm_gateway:read'] }))
            }
        }
    )

    it.each([
        {
            description: 'under the field it names',
            attr: 'label',
            detail: "Project secret API key with label 'CI' already exists.",
            expectedManualErrors: { label: "Project secret API key with label 'CI' already exists." },
            expectedToasts: [],
        },
        {
            description: 'as a toast when it names no field',
            attr: null,
            detail: 'You can only have 100 project secret API keys. Remove an existing key before creating a new one.',
            expectedManualErrors: {},
            expectedToasts: [
                ['You can only have 100 project secret API keys. Remove an existing key before creating a new one.'],
            ],
        },
    ])('shows a server error $description', async ({ attr, detail, expectedManualErrors, expectedToasts }) => {
        jest.spyOn(api.projectSecretApiKeys, 'create').mockRejectedValue(
            new ApiError(detail, 400, undefined, { type: 'validation_error', code: 'invalid_input', detail, attr })
        )
        const toastError = jest.spyOn(lemonToast, 'error').mockImplementation(() => '')
        logic.actions.setEditingKeyId('new')
        logic.actions.setEditingKeyValues({ label: 'CI', scopes: ['endpoint:read'] })

        await logic.asyncActions.submitEditingKey()

        expect(logic.values.editingKeyManualErrors).toEqual(expectedManualErrors)
        expect(logic.values.isEditingKeySubmitting).toBe(false)
        expect(logic.values.editingKeyId).toBe('new')
        expect(toastError.mock.calls).toEqual(expectedToasts)

        logic.actions.setEditingKeyValue('label', 'CI 2')

        expect(logic.values.editingKeyManualErrors).toEqual({})
        expect(logic.values.editingKeyHasErrors).toBe(false)
    })

    it('offers AI observability, dataset, and evaluation scopes on project keys', () => {
        for (const key of ['llm_analytics', 'dataset', 'evaluation']) {
            expect(logic.values.filteredScopes.find((row) => row.key === key)).toMatchObject({ disabledActions: [] })
        }
        expect(logic.values.filteredScopes.find((row) => row.key === 'llm_analytics')?.label).toBe('AI observability')
        expect(logic.values.filteredScopes.find((row) => row.key === 'dataset')?.info).toBe(
            'Datasets, their items, revisions, and retention.'
        )
        expect(logic.values.filteredScopes.find((row) => row.key === 'evaluation')?.info).toBe(
            'Offline experiments, their items, and results.'
        )
    })

    it('names the recipient preference row and says it cannot send email', () => {
        expect(logic.values.filteredScopes.find(({ key }) => key === 'messaging_preference')).toMatchObject({
            label: 'Recipient preference',
            info: expect.stringContaining("can't send email"),
            disabledActions: ['read'],
        })
    })

    it.each([
        { dialog: 'created', show: (key: ProjectSecretAPIKeyApi) => logic.actions.createKeySuccess(key) },
        { dialog: 'rolled', show: (key: ProjectSecretAPIKeyApi) => logic.actions.showRollKeySuccessDialog(key) },
    ])('hides the $dialog key value from session replay and autocapture', ({ show }) => {
        const dialog = jest.spyOn(LemonDialog, 'open').mockImplementation(() => {})
        const key = { ...createKeys(1)[0], value: 'phs_fixture_key_value' }

        show(key)

        expect(dialog).toHaveBeenCalledTimes(1)
        render(<>{dialog.mock.calls[0][0].content}</>)
        expect(screen.getByText(key.value).closest('.ph-no-capture')).not.toBeNull()
    })

    it.each([
        {
            description: 'below the backend limit',
            keyCount: MAX_PROJECT_API_KEYS_PER_PROJECT - 1,
            expectedDisabled: false,
        },
        {
            description: 'at the backend limit',
            keyCount: MAX_PROJECT_API_KEYS_PER_PROJECT,
            expectedDisabled: true,
        },
    ])('sets creation availability $description', ({ keyCount, expectedDisabled }) => {
        logic.actions.loadKeysSuccess(createKeys(keyCount))
        render(<ProjectSecretAPIKeys />)

        const button = screen.getByText('Create project secret API key').closest('button')
        if (expectedDisabled) {
            expect(button).toHaveAttribute('aria-disabled', 'true')
        } else {
            expect(button).not.toHaveAttribute('aria-disabled', 'true')
        }
    })

    it('lists and creates keys in the active environment when its project ID differs', async () => {
        const environmentId = MOCK_DEFAULT_TEAM.id
        const projectId = ApiConfig.getCurrentProjectId()
        ApiConfig.setCurrentProjectId(environmentId + 1)
        const keysByTeam = useKeyEndpoint({
            [environmentId]: [{ ...createKeys(1)[0], label: 'Environment key' }],
            [environmentId + 1]: [{ ...createKeys(1)[0], label: 'Parent project key' }],
        })
        try {
            logic.unmount()
            router.actions.push(urls.settings('project-secret-api-keys'), { preset: 'transactional_email' })
            logic.mount()
            render(<ProjectSecretAPIKeys />)

            await waitFor(() => expect(screen.getByText('Environment key')).toBeInTheDocument())
            fireEvent.click(screen.getByText('Create key'))
            await waitFor(() => expect(keysByTeam[environmentId]).toHaveLength(2))
            expect(keysByTeam[environmentId + 1].map(({ label }) => label)).toEqual(['Parent project key'])
        } finally {
            ApiConfig.setCurrentProjectId(projectId)
        }
    })

    const keysUrl = urls.settings('project-secret-api-keys')

    it.each([
        {
            description: 'opens the create dialog on a known preset for an admin',
            path: keysUrl,
            preset: 'transactional_email',
            level: OrganizationMembershipLevel.Admin,
            keyCount: 0,
            visitBeforeKeysLoad: null,
            expectsDialog: true,
        },
        {
            description: 'ignores an unknown preset',
            path: keysUrl,
            preset: 'not_a_preset',
            level: OrganizationMembershipLevel.Admin,
            keyCount: 0,
            visitBeforeKeysLoad: null,
            expectsDialog: false,
        },
        {
            description: 'leaves the page as it is for a member',
            path: keysUrl,
            preset: 'transactional_email',
            level: OrganizationMembershipLevel.Member,
            keyCount: 0,
            visitBeforeKeysLoad: null,
            expectsDialog: false,
        },
        {
            description: 'leaves the page as it is at the key limit',
            path: keysUrl,
            preset: 'transactional_email',
            level: OrganizationMembershipLevel.Admin,
            keyCount: MAX_PROJECT_API_KEYS_PER_PROJECT,
            visitBeforeKeysLoad: null,
            expectsDialog: false,
        },
        {
            description: 'stays closed once the admin left the link before the keys loaded',
            path: keysUrl,
            preset: 'transactional_email',
            level: OrganizationMembershipLevel.Admin,
            keyCount: 0,
            visitBeforeKeysLoad: urls.settings('project'),
            expectsDialog: false,
        },
        {
            description: 'opens the create dialog on a percent-encoded path for an admin',
            path: keysUrl.replace('keys', '%6Beys'),
            preset: 'transactional_email',
            level: OrganizationMembershipLevel.Admin,
            keyCount: 0,
            visitBeforeKeysLoad: null,
            expectsDialog: true,
        },
        {
            description: 'ignores an empty preset',
            path: keysUrl,
            preset: '',
            level: OrganizationMembershipLevel.Admin,
            keyCount: 0,
            visitBeforeKeysLoad: null,
            expectsDialog: false,
        },
    ])(
        '$description from a ?preset= link',
        async ({ path, preset, level, keyCount, visitBeforeKeysLoad, expectsDialog }) => {
            logic.unmount()
            teamLogic.actions.loadCurrentTeamSuccess({ ...MOCK_DEFAULT_TEAM, effective_membership_level: level })
            useKeyEndpoint({ [MOCK_DEFAULT_TEAM.id]: createKeys(keyCount) })
            router.actions.push(path, { preset })
            logic.mount()
            if (visitBeforeKeysLoad) {
                router.actions.push(visitBeforeKeysLoad, { preset })
            }
            render(<ProjectSecretAPIKeys />)
            await screen.findByText(keyCount ? 'Key 0' : 'No project secret API keys')

            if (!visitBeforeKeysLoad) {
                expect(router.values.searchParams).not.toHaveProperty('preset')
            }
            if (expectsDialog) {
                expect(screen.getByText('Create project secret API key', { selector: 'h3' })).toBeInTheDocument()
                expect(screen.getByDisplayValue('Send transactional email')).toBeInTheDocument()
                expect(screen.getByText('Send transactional email')).toBeInTheDocument()
                fireEvent.click(screen.getByText('Create key'))
                const createdRow = (await screen.findByText('transactional_email:write')).closest('tr')!
                expect(
                    within(createdRow)
                        .getAllByText(/^[a-z_]+:(read|write)$/)
                        .map((tag) => tag.textContent)
                ).toEqual(['transactional_email:write'])
            } else {
                expect(screen.queryByText('Create project secret API key', { selector: 'h3' })).not.toBeInTheDocument()
            }
        }
    )
})
