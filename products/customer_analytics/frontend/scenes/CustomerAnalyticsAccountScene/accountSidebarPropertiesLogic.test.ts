import { MOCK_DEFAULT_TEAM, MOCK_DEFAULT_ORGANIZATION_MEMBER } from 'lib/api.mock'

import { waitFor } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'
import posthog from 'posthog-js'

import { userHasAccess } from 'lib/utils/accessControlUtils'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import type { UserBasicType } from '~/types'

import { accountRelationshipsLogic } from '../../components/Accounts/accountRelationshipsLogic'
import { AccountsEvents } from '../../components/Accounts/constants'
import type {
    AccountRelationshipApi,
    AccountRelationshipDefinitionApi,
    CustomPropertyDefinitionApi,
    CustomPropertyValueWriteApi,
    AccountRelationshipWriteApi,
} from '../../generated/api.schemas'
import { accountSidebarConfigLogic } from './accountSidebarConfigLogic'
import { accountSidebarPropertiesLogic } from './accountSidebarPropertiesLogic'
import { isAccountPropertyEditable } from './components/accountPropertyTypes'

jest.mock('lib/utils/accessControlUtils', () => ({ userHasAccess: jest.fn(() => true) }))

const definition: CustomPropertyDefinitionApi = {
    id: 'property-1',
    name: 'Plan',
    key: null,
    display_type: 'text',
    target_type: 'account',
    is_canonical: false,
    source: null,
    created_at: '2026-01-01T00:00:00Z',
    created_by: 1,
    updated_at: null,
    references: [],
    has_workflow_reference: false,
}
const relationshipDefinition: AccountRelationshipDefinitionApi = {
    id: 'relationship-1',
    name: 'Account team',
    is_single_holder: false,
    is_controlled: false,
}
const VALUES_URL = '/api/projects/:project_id/accounts/:account_id/custom_property_values/'
const RELATIONSHIPS_URL = '/api/projects/:project_id/accounts/:account_id/relationships/'

describe('accountSidebarPropertiesLogic', () => {
    let logic: ReturnType<typeof accountSidebarPropertiesLogic.build>
    let storedValue: string | number | boolean | null
    let assignments: AccountRelationshipApi[]

    const assignment = (id: number, definition = relationshipDefinition): AccountRelationshipApi => ({
        id: `assignment-${id}`,
        definition,
        user: { id, email: `member${id}@example.com` },
        started_at: '2026-01-01T00:00:00Z',
        ended_at: null,
        source: null,
    })
    const mount = async (): Promise<void> => {
        logic = accountSidebarPropertiesLogic({ projectId: 1, accountId: 'account-1' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        await waitFor(() => expect(logic.values.sidebarProperties).toHaveLength(2))
    }

    beforeEach(() => {
        initKeaTests()
        storedValue = 'Starter'
        assignments = [assignment(1), assignment(2), assignment(3, { ...relationshipDefinition, id: 'other-role' })]
        useMocks({
            get: {
                '/api/projects/:project_id/user_customer_analytics_config/@me/': {
                    pinned_properties: [
                        { kind: 'relationship', id: relationshipDefinition.id },
                        { kind: 'custom_property', id: definition.id },
                    ],
                },
                '/api/projects/:project_id/custom_property_definitions/': { count: 1, results: [definition] },
                '/api/projects/:project_id/account_relationship_definitions/': {
                    count: 1,
                    results: [relationshipDefinition],
                },
                [VALUES_URL]: ({ params }) =>
                    storedValue === null
                        ? []
                        : [
                              {
                                  id: 'value-1',
                                  definition_id: definition.id,
                                  account_id: params.account_id,
                                  value: params.account_id === 'account-2' ? 'Other account' : storedValue,
                                  created_at: '2026-01-01T00:00:00Z',
                                  created_by_id: 1,
                              },
                          ],
                [RELATIONSHIPS_URL]: () => assignments,
            },
            post: {
                [VALUES_URL]: async ({ request }) => {
                    const body = (await request.json()) as CustomPropertyValueWriteApi
                    storedValue = body.value
                    return storedValue === null
                        ? [204, null]
                        : [201, { id: 'new-value', definition_id: body.definition, value: storedValue }]
                },
                [RELATIONSHIPS_URL]: async ({ request }) => {
                    const body = (await request.json()) as AccountRelationshipWriteApi
                    const next = assignment(body.user)
                    assignments.push(next)
                    return [201, next]
                },
                '/api/projects/:project_id/accounts/:account_id/relationships/:id/end/': ({ params }) => {
                    assignments = assignments.map((row) =>
                        row.id === params.id ? { ...row, ended_at: '2026-01-02T00:00:00Z' } : row
                    )
                    return assignments.find((row) => row.id === params.id)!
                },
            },
        })
    })

    afterEach(() => {
        logic?.unmount()
        resumeKeaLoadersErrors()
        jest.clearAllMocks()
    })

    it('retains existing relationship identities but offers only humans as new candidates', async () => {
        useMocks({
            get: {
                '/api/organizations/:organization/members/': {
                    next: null,
                    results: [
                        {
                            ...MOCK_DEFAULT_ORGANIZATION_MEMBER,
                            user: { ...MOCK_DEFAULT_ORGANIZATION_MEMBER.user, id: 4, type: 'human' },
                        },
                        {
                            ...MOCK_DEFAULT_ORGANIZATION_MEMBER,
                            user: { ...MOCK_DEFAULT_ORGANIZATION_MEMBER.user, id: 5, type: 'service_account' },
                        },
                    ],
                },
            },
        })
        await mount()
        await expectLogic(logic, () => logic.actions.ensureAllMembersLoaded()).toFinishAllListeners()
        expect(logic.values.availableMembers.map((member) => member.id)).toEqual([1, 2, 3, 4])
    })

    it('shows pinned account fields from the account and keeps them read-only', async () => {
        silenceKeaLoadersErrors()
        const accountDataRequest = jest.fn(() => [500, { detail: 'Account data unavailable' }])
        useMocks({
            get: {
                [VALUES_URL]: accountDataRequest,
                [RELATIONSHIPS_URL]: accountDataRequest,
                '/api/projects/:project_id/user_customer_analytics_config/@me/': {
                    pinned_properties: [
                        { kind: 'account_field', id: 'stripe_customer_id' },
                        { kind: 'account_field', id: 'external_id' },
                    ],
                },
                '/api/projects/:project_id/accounts/:id/': ({ params }) => ({
                    id: params.id,
                    external_id: 'org-example',
                    properties: { stripe_customer_id: 'cus_example' },
                }),
            },
        })

        await mount()
        const [stripeField, externalIdField] = logic.values.sidebarProperties
        logic.actions.editProperty(stripeField)

        expect(stripeField).toMatchObject({ key: 'field:stripe_customer_id', value: 'cus_example' })
        expect(externalIdField).toMatchObject({ key: 'field:external_id', value: 'org-example' })
        expect(logic.values.editingPropertyKey).toBeNull()
        expect(logic.values.propertiesPanelState).toBe('ready')
        expect(accountDataRequest).not.toHaveBeenCalled()
    })

    it('defers account data until pinning and recovers the empty state after an account-data failure', async () => {
        silenceKeaLoadersErrors()
        const accountDataRequest = jest.fn(() => [500, { detail: 'Account data unavailable' }])
        useMocks({
            get: {
                '/api/projects/:project_id/user_customer_analytics_config/@me/': { pinned_properties: [] },
                [VALUES_URL]: accountDataRequest,
                [RELATIONSHIPS_URL]: accountDataRequest,
            },
            patch: {
                '/api/projects/:project_id/user_customer_analytics_config/@me/': async ({ request }) => [
                    200,
                    await request.json(),
                ],
            },
        })
        logic = accountSidebarPropertiesLogic({ projectId: 1, accountId: 'account-1' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners().toMatchValues({
            propertyData: null,
            propertyDataLoadFailed: false,
            sidebarProperties: [],
        })
        expect(accountDataRequest).not.toHaveBeenCalled()
        const config = accountSidebarConfigLogic({ projectId: 1 })
        config.actions.beginConfiguring()
        config.actions.setDraftPinnedProperties([{ kind: 'custom_property', id: definition.id }])
        expect(config.values.canSavePinnedProperties).toBe(true)
        await expectLogic(logic, () => config.actions.savePinnedProperties()).toFinishAllListeners()
        expect(logic.values.propertyDataLoadFailed).toBe(true)
        expect(accountDataRequest).toHaveBeenCalled()
        accountDataRequest.mockClear()
        config.actions.beginConfiguring()
        config.actions.setDraftPinnedProperties([])
        await expectLogic(logic, () => config.actions.savePinnedProperties()).toFinishAllListeners()
        expect(logic.values.propertyDataLoadFailed).toBe(false)
        expect(logic.values.sidebarProperties).toEqual([])
        expect(accountDataRequest).not.toHaveBeenCalled()
    })

    it('loads property data after following a default from empty personal pins', async () => {
        useMocks({
            get: {
                '/api/projects/:project_id/user_customer_analytics_config/@me/': {
                    pinned_properties: [],
                    pinned_properties_source: { kind: 'personal', roles: [] },
                    available_default_pinned_properties: [
                        {
                            source: { kind: 'project', role: null },
                            pinned_properties: [{ kind: 'custom_property', id: definition.id }],
                        },
                    ],
                },
            },
            patch: {
                '/api/projects/:project_id/user_customer_analytics_config/@me/': () => [
                    200,
                    {
                        pinned_properties: [{ kind: 'custom_property', id: definition.id }],
                        pinned_properties_source: { kind: 'project', roles: [] },
                        available_default_pinned_properties: [
                            {
                                source: { kind: 'project', role: null },
                                pinned_properties: [{ kind: 'custom_property', id: definition.id }],
                            },
                        ],
                    },
                ],
            },
        })
        logic = accountSidebarPropertiesLogic({ projectId: 1, accountId: 'account-1' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners().toMatchValues({
            propertyData: null,
            propertiesPanelState: 'ready',
            sidebarProperties: [],
        })

        const config = accountSidebarConfigLogic({ projectId: 1 })
        config.actions.beginConfiguring()
        config.actions.resetDraftToDefault(config.values.availableDefaultPinnedProperties[0])
        await expectLogic(logic, () => config.actions.savePinnedProperties()).toFinishAllListeners()

        expect(logic.values.propertiesPanelState).toBe('ready')
        expect(logic.values.sidebarProperties).toMatchObject([{ key: 'custom:property-1', value: 'Starter' }])
    })

    it('blocks the panel only until properties load, then keeps them through a failed refresh', async () => {
        silenceKeaLoadersErrors()
        let accountDataFails = true
        const accountData = <T>(rows: () => T): (() => T | [number, { detail: string }]) => {
            return () => (accountDataFails ? [500, { detail: 'Account data unavailable' }] : rows())
        }
        useMocks({
            get: {
                [VALUES_URL]: accountData(() => [{ id: 'value-1', definition_id: definition.id, value: storedValue }]),
                [RELATIONSHIPS_URL]: accountData(() => assignments),
            },
        })
        logic = accountSidebarPropertiesLogic({ projectId: 1, accountId: 'account-1' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners().toMatchValues({
            propertiesPanelState: 'failed',
            propertiesRefreshFailed: false,
            sidebarProperties: [],
        })

        accountDataFails = false
        await expectLogic(logic, () => logic.actions.loadPropertyData())
            .toFinishAllListeners()
            .toMatchValues({ propertiesPanelState: 'ready', propertiesRefreshFailed: false })

        accountDataFails = true
        logic.actions.editProperty(logic.values.sidebarProperties[1])
        await expectLogic(logic, () => logic.actions.loadPropertyData())
            .toFinishAllListeners()
            .toMatchValues({
                propertiesPanelState: 'ready',
                propertiesRefreshFailed: true,
                editingPropertyKey: 'custom:property-1',
            })
        expect(logic.values.sidebarProperties[1]).toMatchObject({ value: 'Starter' })
    })

    it('refreshes from relationship-tab changes without mounting that tab for the sidebar', async () => {
        logic = accountSidebarPropertiesLogic({ projectId: MOCK_DEFAULT_TEAM.id, accountId: 'account-1' })
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(accountRelationshipsLogic.findMounted({ accountId: 'account-1' })).toBeNull()
        const tab = accountRelationshipsLogic({ accountId: 'account-1' })
        tab.mount()
        try {
            await expectLogic(tab).toFinishAllListeners()
            await expectLogic(logic, () =>
                tab.actions.assignRelationship(relationshipDefinition, { id: 4 } as UserBasicType)
            ).toFinishAllListeners()
            expect(logic.values.sidebarProperties[0]).toMatchObject({ members: [{ id: 1 }, { id: 2 }, { id: 4 }] })
        } finally {
            tab.unmount()
        }
    })

    it.each([
        { kind: 'custom', timelineReads: 0, expectedMembers: [1, 2] },
        { kind: 'relationship', timelineReads: 2, expectedMembers: [2, 4] },
    ])(
        'refreshes only changed data once after a $kind widget save',
        async ({ kind, timelineReads, expectedMembers }) => {
            const readValues = jest.fn(() => [{ id: 'value-1', definition_id: definition.id, value: storedValue }])
            const readTimeline = jest.fn(() => assignments)
            useMocks({
                get: {
                    [VALUES_URL]: readValues,
                    [RELATIONSHIPS_URL]: ({ request }) =>
                        new URL(request.url).searchParams.has('include_history') ? readTimeline() : assignments,
                },
            })
            logic = accountSidebarPropertiesLogic({
                projectId: MOCK_DEFAULT_TEAM.id,
                accountId: 'account-1',
                instanceId: 'view:properties',
                propertyReferences: [
                    { kind: 'custom_property', id: definition.id },
                    { kind: 'relationship', id: relationshipDefinition.id },
                ],
            })
            logic.mount()
            const first = accountRelationshipsLogic({ accountId: 'account-1', instanceId: 'first' })
            const second = accountRelationshipsLogic({ accountId: 'account-1', instanceId: 'second' })
            first.mount()
            second.mount()
            try {
                await expectLogic(logic).toFinishAllListeners()
                readValues.mockClear()
                readTimeline.mockClear()
                await expectLogic(logic, () => {
                    if (kind === 'custom') {
                        logic.actions.saveCustomProperty('custom:property-1', 'Changed', 'account_view')
                    } else {
                        logic.actions.saveRelationship('relationship:relationship-1', expectedMembers, 'account_view')
                    }
                }).toFinishAllListeners()
                expect(logic.values.sidebarProperties[0]).toMatchObject({
                    value: kind === 'custom' ? 'Changed' : 'Starter',
                })
                for (const tile of [first, second]) {
                    expect(
                        tile.values.activeRelationships
                            .filter((row) => row.definition.id === relationshipDefinition.id)
                            .map((row) => row.user?.id)
                    ).toEqual(expectedMembers)
                }
                expect(readValues).toHaveBeenCalledTimes(1)
                expect(readTimeline).toHaveBeenCalledTimes(timelineReads)
            } finally {
                first.unmount()
                second.unmount()
            }
        }
    )

    it.each([
        ['text', 'Growth'],
        ['number', 0],
        ['boolean', false],
        ['clear', null],
    ])('saves %s values and reloads the row', async (_, value) => {
        const captureSpy = jest.spyOn(posthog, 'capture')
        await mount()
        const property = logic.values.sidebarProperties[1]
        logic.actions.editProperty(property)
        await expectLogic(logic, () => logic.actions.saveCustomProperty(property.key, value))
            .toFinishAllListeners()
            .toMatchValues({ editingPropertyKey: null, savingPropertyKey: null })
        expect(storedValue).toBe(value)
        expect(logic.values.sidebarProperties[1]).toMatchObject({ value })
        expect(captureSpy).toHaveBeenCalledWith(AccountsEvents.CustomPropertyUpdated, {
            display_type: 'text',
            workflow_reference: false,
            source: 'account_sidebar',
        })
    })

    it.each([
        { source: undefined, expectedSource: 'account_sidebar' },
        { source: 'list_expansion', expectedSource: 'list_expansion' },
        { source: 'account_view', expectedSource: 'account_view' },
    ] as const)(
        'reports saved values and assignments with $expectedSource attribution',
        async ({ source, expectedSource }) => {
            const capture = jest.spyOn(posthog, 'capture').mockImplementation()
            await mount()
            await expectLogic(logic, () =>
                logic.actions.saveCustomProperty('custom:property-1', 'Growth', source)
            ).toFinishAllListeners()
            expect(capture).toHaveBeenCalledWith(AccountsEvents.CustomPropertyUpdated, {
                display_type: 'text',
                workflow_reference: false,
                source: expectedSource,
            })
            await expectLogic(logic, () =>
                logic.actions.saveRelationship('relationship:relationship-1', [2], source)
            ).toFinishAllListeners()
            expect(capture).toHaveBeenCalledWith(AccountsEvents.RoleAssigned, {
                ...(source === 'account_view' ? {} : { role: relationshipDefinition.name }),
                is_assigned: true,
                assigned_user_id: 2,
                source: expectedSource,
            })
        }
    )

    it('keeps the editor and existing value after a failed save', async () => {
        silenceKeaLoadersErrors()
        useMocks({ post: { [VALUES_URL]: () => [400, { detail: 'Invalid value' }] } })
        await mount()
        logic.actions.editProperty(logic.values.sidebarProperties[1])
        await expectLogic(logic, () => logic.actions.saveCustomProperty('custom:property-1', 'invalid'))
            .toFinishAllListeners()
            .toMatchValues({
                editingPropertyKey: 'custom:property-1',
                savingPropertyKey: null,
                propertySaveFailed: true,
            })
        expect(logic.values.sidebarProperties[1]).toMatchObject({ value: 'Starter' })
    })

    it('replaces a multi-holder selection without ending retained or unrelated assignments', async () => {
        const captureSpy = jest.spyOn(posthog, 'capture')
        await mount()
        await expectLogic(logic, () =>
            logic.actions.saveRelationship('relationship:relationship-1', [2, 4])
        ).toFinishAllListeners()
        expect(
            assignments
                .filter((row) => !row.ended_at)
                .map((row) => row.user?.id)
                .sort()
        ).toEqual([2, 3, 4])
        expect(logic.values.sidebarProperties[0]).toMatchObject({ members: [{ id: 2 }, { id: 4 }] })
        await expectLogic(logic, () =>
            logic.actions.saveRelationship('relationship:relationship-1', [])
        ).toFinishAllListeners()
        expect(assignments.filter((row) => !row.ended_at).map((row) => row.user?.id)).toEqual([3])
        expect(assignments).toHaveLength(4)
        expect(captureSpy).toHaveBeenCalledWith(AccountsEvents.RoleAssigned, {
            role: relationshipDefinition.name,
            is_assigned: true,
            assigned_user_id: null,
            source: 'account_sidebar',
        })
    })

    it.each([
        { label: 'unchanged', desired: [1, 2], expected: [2, 4], reassign: false },
        { label: 'added holder', desired: [1, 2, 5], expected: [2, 4, 5], reassign: false },
        { label: 'removed holder', desired: [2, 5], expected: [2, 4, 5], reassign: false },
        { label: 'reassigned holder', desired: [2, 5], expected: [1, 2, 4, 5], reassign: true },
    ])('preserves concurrent assignments when saving $label', async ({ desired, expected, reassign }) => {
        await mount()
        logic.actions.editProperty(logic.values.sidebarProperties[0])
        assignments = assignments.map((row) =>
            row.id === 'assignment-1' ? { ...row, ended_at: '2026-01-02T00:00:00Z' } : row
        )
        assignments.push(assignment(4))
        if (reassign) {
            assignments.push({ ...assignment(1), id: 'concurrent-reassignment' })
        }
        await expectLogic(logic, () => logic.actions.loadPropertyData()).toFinishAllListeners()
        await expectLogic(logic, () =>
            logic.actions.saveRelationship('relationship:relationship-1', desired)
        ).toFinishAllListeners()
        const property = logic.values.sidebarProperties[0]
        expect(property.kind === 'relationship' && property.members.map((member) => member.id).sort()).toEqual(expected)
        expect(assignments.find((row) => row.id === 'assignment-4')?.ended_at).toBeNull()
    })

    it('retains loaded rows and the edit after both a save and its refresh fail', async () => {
        silenceKeaLoadersErrors()
        await mount()
        logic.actions.editProperty(logic.values.sidebarProperties[0])
        const data = logic.values.propertyData
        useMocks({
            get: {
                [VALUES_URL]: () => [500, { detail: 'Unavailable' }],
                [RELATIONSHIPS_URL]: () => [500, { detail: 'Unavailable' }],
            },
        })
        await expectLogic(logic, () => logic.actions.saveRelationship('relationship:relationship-1', [2, 4]))
            .toFinishAllListeners()
            .toMatchValues({
                propertySaveFailed: true,
                propertyDataLoadFailed: true,
                editingPropertyKey: 'relationship:relationship-1',
            })
        expect(logic.values.propertyData).toEqual(data)
        expect(logic.values.sidebarProperties).toHaveLength(2)
    })

    it.each([true, false])(
        'retries a partial addition without duplicates (keep the addition: %s)',
        async (keepAddition) => {
            silenceKeaLoadersErrors()
            let fail = true
            useMocks({
                post: {
                    [RELATIONSHIPS_URL]: async ({ request }) => {
                        const { user } = (await request.json()) as AccountRelationshipWriteApi
                        if (user === 5 && fail) {
                            return [500, { detail: 'Try again' }]
                        }
                        const row = assignment(user)
                        assignments.push(row)
                        return [201, row]
                    },
                },
            })
            await mount()
            logic.actions.editProperty(logic.values.sidebarProperties[0])
            await expectLogic(logic, () => logic.actions.saveRelationship('relationship:relationship-1', [2, 4, 5]))
                .toFinishAllListeners()
                .toMatchValues({ propertySaveFailed: true, editingPropertyKey: 'relationship:relationship-1' })
            expect(logic.values.sidebarProperties[0]).toMatchObject({ members: [{ id: 1 }, { id: 2 }, { id: 4 }] })
            fail = false
            await expectLogic(logic, () =>
                logic.actions.saveRelationship('relationship:relationship-1', keepAddition ? [2, 4, 5] : [2, 5])
            )
                .toFinishAllListeners()
                .toMatchValues({ propertySaveFailed: false, editingPropertyKey: null })
            expect(assignments.filter((row) => row.user?.id === 4)).toHaveLength(1)
            expect(logic.values.sidebarProperties[0]).toMatchObject({
                members: (keepAddition ? [2, 4, 5] : [2, 5]).map((id) => ({ id })),
            })
        }
    )

    it('can restore its own ended holder when changing a draft after a partial failure', async () => {
        silenceKeaLoadersErrors()
        let fail = true
        useMocks({
            post: {
                '/api/projects/:project_id/accounts/:account_id/relationships/:id/end/': ({ params }) => {
                    if (params.id === 'assignment-2' && fail) {
                        return [500, { detail: 'Try again' }]
                    }
                    assignments = assignments.map((row) =>
                        row.id === params.id ? { ...row, ended_at: '2026-01-02T00:00:00Z' } : row
                    )
                    return assignments.find((row) => row.id === params.id)!
                },
                [RELATIONSHIPS_URL]: async ({ request }) => {
                    const { user } = (await request.json()) as AccountRelationshipWriteApi
                    const row = { ...assignment(user), id: `restored-${user}` }
                    assignments.push(row)
                    return [201, row]
                },
            },
        })
        await mount()
        logic.actions.editProperty(logic.values.sidebarProperties[0])
        await expectLogic(logic, () => logic.actions.saveRelationship('relationship:relationship-1', []))
            .toFinishAllListeners()
            .toMatchValues({ propertySaveFailed: true })
        fail = false
        await expectLogic(logic, () => logic.actions.saveRelationship('relationship:relationship-1', [1]))
            .toFinishAllListeners()
            .toMatchValues({ propertySaveFailed: false })
        expect(logic.values.sidebarProperties[0]).toMatchObject({ members: [{ id: 1 }] })
        expect(assignments.filter((row) => row.user?.id === 1)).toHaveLength(2)
    })

    it('lets the server end the previous single-holder assignment when replacing it', async () => {
        const single = { ...relationshipDefinition, is_single_holder: true }
        assignments = [assignment(1, single)]
        const endRequest = jest.fn(() => [409, { detail: 'Already ended' }])
        useMocks({
            get: { '/api/projects/:project_id/account_relationship_definitions/': { count: 1, results: [single] } },
            post: {
                [RELATIONSHIPS_URL]: async ({ request }) => {
                    const { user } = (await request.json()) as AccountRelationshipWriteApi
                    assignments = assignments.map((row) => ({ ...row, ended_at: '2026-01-02T00:00:00Z' }))
                    const row = assignment(user, single)
                    assignments.push(row)
                    return [201, row]
                },
                '/api/projects/:project_id/accounts/:account_id/relationships/:id/end/': endRequest,
            },
        })
        await mount()
        await expectLogic(logic, () =>
            logic.actions.saveRelationship('relationship:relationship-1', [2, 3])
        ).toFinishAllListeners()
        expect(assignments).toHaveLength(1)
        await expectLogic(logic, () => logic.actions.saveRelationship('relationship:relationship-1', [2]))
            .toFinishAllListeners()
            .toMatchValues({ propertySaveFailed: false })
        expect(logic.values.sidebarProperties[0]).toMatchObject({ members: [{ id: 2 }] })
        expect(assignments).toHaveLength(2)
        expect(endRequest).not.toHaveBeenCalled()
    })

    it('does not edit or save properties without resource-level editor access', async () => {
        jest.mocked(userHasAccess).mockReturnValueOnce(false)
        await mount()
        const write = jest.fn()
        useMocks({ post: { [VALUES_URL]: write, [RELATIONSHIPS_URL]: write } })
        for (const property of logic.values.sidebarProperties) {
            expect(isAccountPropertyEditable(property)).toBe(false)
            logic.actions.editProperty(property)
        }
        await expectLogic(logic, () => {
            logic.actions.saveCustomProperty('custom:property-1', 'blocked')
            logic.actions.saveRelationship('relationship:relationship-1', [4])
        }).toFinishAllListeners()
        expect(logic.values.editingPropertyKey).toBeNull()
        expect(write).not.toHaveBeenCalled()
    })

    it('loads values when an empty widget is configured without remounting it', async () => {
        useMocks({
            get: { '/api/projects/:project_id/user_customer_analytics_config/@me/': { pinned_properties: [] } },
        })
        const props = { projectId: 1, accountId: 'account-1', instanceId: 'view:first', propertyReferences: [] }
        logic = accountSidebarPropertiesLogic(props)
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.propertyData).toBeNull()
        expect(logic.values.propertiesPanelState).toBe('ready')
        accountSidebarPropertiesLogic.build({
            ...props,
            propertyReferences: [{ kind: 'custom_property', id: definition.id }],
        })
        await expectLogic(logic).toFinishAllListeners()
        expect(logic.values.propertiesPanelState).toBe('ready')
        expect(logic.values.sidebarProperties).toMatchObject([{ key: 'custom:property-1', value: 'Starter' }])
        expect(accountSidebarConfigLogic({ projectId: 1 }).values.config?.pinned_properties).toEqual([])
    })

    it('keeps widget selections and edits separate while sharing saved values with the sidebar', async () => {
        silenceKeaLoadersErrors()
        await mount()
        const first = accountSidebarPropertiesLogic({
            projectId: 1,
            accountId: 'account-1',
            instanceId: 'view:first',
            propertyReferences: [{ kind: 'custom_property', id: definition.id }],
        })
        const second = accountSidebarPropertiesLogic({
            projectId: 1,
            accountId: 'account-1',
            instanceId: 'view:second',
            propertyReferences: [
                { kind: 'custom_property', id: definition.id },
                { kind: 'relationship', id: relationshipDefinition.id },
            ],
        })
        first.mount()
        second.mount()
        try {
            await expectLogic(first).toFinishAllListeners()
            await expectLogic(second).toFinishAllListeners()
            expect(first.values.sidebarProperties.map(({ key }) => key)).toEqual(['custom:property-1'])
            expect(second.values.sidebarProperties.map(({ key }) => key)).toEqual([
                'custom:property-1',
                'relationship:relationship-1',
            ])
            first.actions.editProperty(first.values.sidebarProperties[0])
            second.actions.editProperty(second.values.sidebarProperties[1])
            useMocks({ post: { [VALUES_URL]: () => [500, { detail: 'Try again' }] } })
            await expectLogic(first, () =>
                first.actions.saveCustomProperty('custom:property-1', 'Changed', 'account_view')
            ).toFinishAllListeners()
            expect(first.values.propertySaveFailed).toBe(true)
            expect(first.values.editingPropertyKey).toBe('custom:property-1')
            expect(second.values.editingPropertyKey).toBe('relationship:relationship-1')
            useMocks({
                post: {
                    [VALUES_URL]: async ({ request }) => {
                        const body = (await request.json()) as CustomPropertyValueWriteApi
                        storedValue = body.value
                        return [201, { id: 'saved-value', definition_id: body.definition, value: storedValue }]
                    },
                },
            })
            await expectLogic(first, () =>
                first.actions.saveCustomProperty('custom:property-1', 'Changed', 'account_view')
            ).toFinishAllListeners()
            await waitFor(() => expect(second.values.sidebarProperties[0]).toMatchObject({ value: 'Changed' }))
            expect(logic.values.sidebarProperties[1]).toMatchObject({ value: 'Changed' })
            expect(second.values.editingPropertyKey).toBe('relationship:relationship-1')
            expect(accountSidebarConfigLogic({ projectId: 1 }).values.config?.pinned_properties).toEqual([
                { kind: 'relationship', id: relationshipDefinition.id },
                { kind: 'custom_property', id: definition.id },
            ])
        } finally {
            first.unmount()
            second.unmount()
        }
    })

    it('does not show another account values while loading', async () => {
        await mount()
        const other = accountSidebarPropertiesLogic({ projectId: 1, accountId: 'account-2' })
        other.mount()
        try {
            expect(other.values.sidebarProperties).toEqual([])
            await expectLogic(other).toFinishAllListeners()
            expect(other.values.sidebarProperties[1]).toMatchObject({ value: 'Other account' })
            expect(logic.values.sidebarProperties[1]).toMatchObject({ value: 'Starter' })
        } finally {
            other.unmount()
        }
    })

    it.each([
        ['canonical', { is_canonical: true }],
        ['warehouse', { source: { id: 'source-1' } }],
        ['workflow', { has_workflow_reference: true }],
    ])('resolves %s provenance and restricts editing', async (provenance, overrides) => {
        useMocks({
            get: {
                '/api/projects/:project_id/custom_property_definitions/': {
                    count: 1,
                    results: [{ ...definition, ...overrides }],
                },
            },
        })
        await mount()
        const property = logic.values.sidebarProperties[1]
        expect(property).toMatchObject({ provenance })
        logic.actions.editProperty(property)
        expect(logic.values.editingPropertyKey).toBe(provenance === 'workflow' ? property.key : null)
        await expectLogic(logic, () => logic.actions.saveCustomProperty(property.key, 'Updated')).toFinishAllListeners()
        expect(storedValue).toBe(provenance === 'workflow' ? 'Updated' : 'Starter')
    })
})
