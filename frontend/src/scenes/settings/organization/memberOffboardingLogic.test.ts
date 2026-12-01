jest.unmock('lib/utils/concurrencyController')

import { MOCK_DEFAULT_ORGANIZATION_MEMBER, MOCK_SECOND_ORGANIZATION_MEMBER } from 'lib/api.mock'

import { waitFor } from '@testing-library/react'
import { expectLogic } from 'kea-test-utils'

import api from 'lib/api'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'

import { useMocks } from '~/mocks/jest'
import { membersLogic } from '~/models/membersLogic'
import { initKeaTests } from '~/test/init'

import { memberOffboardingLogic } from './memberOffboardingLogic'

const resources = [
    {
        id: 'public_link:dashboard:1:1',
        resource_id: '1',
        kind: 'dashboard',
        name: 'Product overview',
        team_id: 1,
        project_name: 'Website',
    },
    {
        id: 'public_link:insight:1:2',
        resource_id: '2',
        kind: 'insight',
        name: 'Weekly acquisition',
        team_id: 1,
        project_name: 'Website',
    },
]

const connection = { ...resources[0], id: 'mcp_shared_connection:1', kind: 'mcp_shared_connection' }

const keysResponse = (hasKeys: boolean): Record<string, unknown> => ({
    has_keys: hasKeys,
    has_keys_active_last_week: false,
    keys: hasKeys ? [{ name: 'Nightly export', last_used_at: null }] : [],
})

describe('memberOffboardingLogic', () => {
    let logic: ReturnType<typeof memberOffboardingLogic.build>
    let submitted: unknown[]
    let updates: unknown[]

    beforeEach(() => {
        submitted = []
        updates = []
        useMocks({
            get: {
                '/api/organizations/:organization/members/:user/offboarding_preview/': resources,
                '/api/organizations/:organization/members/:user/scoped_api_keys/': { has_keys: false, keys: [] },
            },
            patch: {
                '/api/projects/:project/:kind/:resource/sharing/': async ({ request }) => {
                    updates.push({ path: new URL(request.url).pathname, body: await request.json() })
                    return [204, null]
                },
            },
            delete: {
                '/api/organizations/:organization/members/:user/': () => {
                    submitted.push('remove')
                    return [204, null]
                },
            },
        })
        initKeaTests()
        logic = memberOffboardingLogic()
        logic.mount()
    })

    it('saves toggles immediately and removes the member without changing resources again', async () => {
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toFinishAllListeners()
        expect(logic.values.resources).toEqual(resources)
        expect(logic.values.keep).toEqual(resources.map((resource) => resource.id))
        membersLogic.actions.loadAllMembersSuccess([MOCK_DEFAULT_ORGANIZATION_MEMBER, MOCK_SECOND_ORGANIZATION_MEMBER])
        await expectLogic(logic, () => {
            logic.actions.setKeep(resources[0].id, false)
            expect(logic.values.savingResourceIds).toEqual([resources[0].id])
        }).toFinishAllListeners()
        expect(logic.values.savingResourceIds).toEqual([])
        expect(updates).toEqual([{ path: '/api/projects/1/dashboards/1/sharing/', body: { enabled: false } }])
        expect(submitted).toEqual([])
        await expectLogic(logic, () => logic.actions.remove()).toDispatchActions(['removeSuccess'])
        expect(submitted).toEqual(['remove'])
        expect(logic.values.member).toBeNull()
        expect(membersLogic.values.members).toEqual([MOCK_DEFAULT_ORGANIZATION_MEMBER])
        expect(membersLogic.values.membersLoading).toBe(false)
    })

    it('disables selected resources immediately and cancellation does not undo the change', async () => {
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toFinishAllListeners()
        await expectLogic(logic, () => logic.actions.disableResources([resources[0].id])).toFinishAllListeners()
        expect(updates).toEqual([{ path: '/api/projects/1/dashboards/1/sharing/', body: { enabled: false } }])
        expect(logic.values.keep).toEqual([resources[1].id])
        logic.actions.close()
        expect(submitted).toEqual([])
        expect(updates).toHaveLength(1)
    })

    it('keeps the previous toggle state when saving fails and allows retry', async () => {
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toFinishAllListeners()
        useMocks({
            patch: {
                '/api/projects/:project/:kind/:resource/sharing/': () => [500, { detail: 'Save failed' }],
            },
        })
        await expectLogic(logic, () => logic.actions.setKeep(resources[0].id, false)).toDispatchActions([
            'saveResourcesSuccess',
        ])
        expect(logic.values.keep).toEqual(resources.map((resource) => resource.id))
        expect(logic.values.savingResourcesLoading).toBe(false)
        expect(logic.values.savingResourceIds).toEqual([])
        useMocks({
            patch: { '/api/projects/:project/:kind/:resource/sharing/': () => [204, null] },
        })
        await expectLogic(logic, () => logic.actions.setKeep(resources[0].id, false)).toDispatchActions([
            'saveResourcesSuccess',
        ])
        expect(logic.values.keep).toEqual([resources[1].id])
        await expectLogic(logic, () => logic.actions.setKeep(resources[0].id, true)).toDispatchActions([
            'saveResourcesSuccess',
        ])
        expect(logic.values.keep).toContain(resources[0].id)
    })

    it('explains why the organization policy prevents re-enabling a public link', async () => {
        const toast = jest.spyOn(lemonToast, 'error')
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toFinishAllListeners()
        await expectLogic(logic, () => logic.actions.setKeep(resources[0].id, false)).toFinishAllListeners()
        useMocks({
            patch: {
                '/api/projects/1/dashboards/1/sharing/': () => [
                    403,
                    { detail: 'Public sharing is disabled for this organization.' },
                ],
            },
        })
        await expectLogic(logic, () => logic.actions.setKeep(resources[0].id, true)).toFinishAllListeners()
        expect(logic.values.keep).toEqual([resources[1].id])
        expect(logic.values.savingResourceIds).toEqual([])
        expect(toast).toHaveBeenLastCalledWith(
            "Couldn't update Product overview. Public sharing is disabled for this organization."
        )
        toast.mockRestore()
    })

    it('keeps successful bulk changes when another resource fails', async () => {
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toFinishAllListeners()
        useMocks({ patch: { '/api/projects/1/insights/2/sharing/': () => [403, { detail: 'Cannot edit' }] } })
        await expectLogic(logic, () =>
            logic.actions.disableResources(resources.map((resource) => resource.id))
        ).toFinishAllListeners()
        expect(logic.values.keep).toEqual([resources[1].id])
        expect(logic.values.savingResourcesLoading).toBe(false)
    })

    it('uses each resource’s project and API identifier for sharing updates', async () => {
        const notebook = {
            ...resources[0],
            id: 'public_link:notebook:2:uuid',
            kind: 'notebook',
            team_id: 2,
            resource_id: 'short-id',
        }
        const recording = {
            ...resources[0],
            id: 'public_link:recording:3:uuid',
            kind: 'recording',
            team_id: 3,
            resource_id: 'session-id',
        }
        useMocks({
            get: { '/api/organizations/:organization/members/:user/offboarding_preview/': [notebook, recording] },
        })
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toFinishAllListeners()
        await expectLogic(logic, () =>
            logic.actions.disableResources([notebook.id, recording.id])
        ).toFinishAllListeners()
        expect(updates).toEqual(
            expect.arrayContaining([
                { path: '/api/projects/2/notebooks/short-id/sharing/', body: { enabled: false } },
                { path: '/api/projects/3/session_recordings/session-id/sharing/', body: { enabled: false } },
            ])
        )
        expect(logic.values.keep).toEqual([])
    })

    it.each([false, true])(
        'transfers selected subscriptions and alerts, retaining failures for retry (%s)',
        async (failAlert) => {
            const subscription = { ...resources[0], id: 'subscription:1', resource_id: '1', kind: 'subscription' }
            const alert = { ...resources[0], id: 'alert:2', resource_id: '2', kind: 'alert', team_id: 2 }
            useMocks({
                get: {
                    '/api/organizations/:organization/members/:user/offboarding_preview/': [
                        subscription,
                        alert,
                        resources[0],
                    ],
                },
                post: {
                    '/api/projects/:project/:kind/:resource/take_ownership/': async ({ request }) => {
                        updates.push({ path: new URL(request.url).pathname, body: await request.json() })
                        return request.url.includes('/alerts/') && failAlert
                            ? [400, { detail: 'The new owner cannot access this insight.' }]
                            : [200, {}]
                    },
                },
            })
            await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toFinishAllListeners()
            logic.actions.openTransfer([subscription.id, alert.id])
            logic.actions.setTransferOwner(MOCK_DEFAULT_ORGANIZATION_MEMBER.user)
            await expectLogic(logic, () => logic.actions.transferOwnership()).toFinishAllListeners()

            expect(updates).toEqual(
                expect.arrayContaining([
                    {
                        path: '/api/projects/1/subscriptions/1/take_ownership/',
                        body: { user_uuid: MOCK_DEFAULT_ORGANIZATION_MEMBER.user.uuid },
                    },
                    {
                        path: '/api/projects/2/alerts/2/take_ownership/',
                        body: { user_uuid: MOCK_DEFAULT_ORGANIZATION_MEMBER.user.uuid },
                    },
                ])
            )
            expect(logic.values.resources).toEqual(failAlert ? [alert, resources[0]] : [resources[0]])
            expect(logic.values.transferIds).toEqual(failAlert ? [alert.id] : [])
            expect(submitted).toEqual([])
        }
    )

    it('limits bulk updates to five requests in flight', async () => {
        const manyResources = Array.from({ length: 12 }, (_, index) => ({
            ...resources[0],
            id: `public_link:dashboard:1:${index + 1}`,
            resource_id: String(index + 1),
        }))
        useMocks({ get: { '/api/organizations/:organization/members/:user/offboarding_preview/': manyResources } })
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toFinishAllListeners()
        let release = (): void => {}
        const gate = new Promise<void>((resolve) => {
            release = resolve
        })
        let active = 0
        let peak = 0
        const update = jest.spyOn(api, 'update').mockImplementation(async () => {
            active++
            peak = Math.max(peak, active)
            await gate
            active--
            return {}
        })
        const saving = expectLogic(logic, () =>
            logic.actions.disableResources(manyResources.map((resource) => resource.id))
        ).toFinishAllListeners()
        try {
            await waitFor(() => expect(update).toHaveBeenCalledTimes(5))
        } finally {
            release()
            await saving
            update.mockRestore()
        }
        expect(peak).toBe(5)
        expect(logic.values.keep).toEqual([])
    })

    it('summarizes the selected resource types, including selections beyond one page', async () => {
        const mixedResources = [
            ...resources,
            { ...resources[0], id: 'dashboard:2' },
            { ...resources[0], id: 'dashboard:3' },
            { ...resources[0], id: 'notebook:1', kind: 'notebook' },
            { ...resources[0], id: 'recording:1', kind: 'recording' },
        ]
        useMocks({ get: { '/api/organizations/:organization/members/:user/offboarding_preview/': mixedResources } })
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toFinishAllListeners()
        expect(logic.values.getSelectionLabel([mixedResources[4].id]).replaceAll('\u00a0', ' ')).toBe('1 notebook')
        expect(
            logic.values.getSelectionLabel(mixedResources.map((resource) => resource.id)).replaceAll('\u00a0', ' ')
        ).toBe('3 dashboards, 1 insight, 1 notebook, 1 recording')
    })

    it('reviews public links, subscriptions and alerts together and keeps them enabled by default', async () => {
        const subscription = {
            ...resources[0],
            id: 'subscription:1',
            resource_id: '1',
            kind: 'subscription',
            name: 'Weekly report',
        }
        const alert = { ...resources[0], id: 'alert:1', resource_id: '1', kind: 'alert', name: 'Usage alert' }
        useMocks({
            get: {
                '/api/organizations/:organization/members/:user/offboarding_preview/': [
                    ...resources,
                    subscription,
                    alert,
                ],
            },
        })
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toFinishAllListeners()
        expect(logic.values.publicResources).toEqual(resources)
        expect(logic.values.subscriptions).toEqual([subscription, alert])
        expect(logic.values.keep).toEqual([...resources.map((resource) => resource.id), subscription.id, alert.id])
        useMocks({
            patch: {
                '/api/projects/:project/:kind/:id/': async ({ request }) => {
                    updates.push({ path: new URL(request.url).pathname, body: await request.json() })
                    return [200, {}]
                },
            },
        })
        await expectLogic(logic, () =>
            logic.actions.disableResources([subscription.id, alert.id])
        ).toFinishAllListeners()
        expect(updates).toEqual(
            expect.arrayContaining([
                { path: '/api/projects/1/subscriptions/1/', body: { enabled: false, send_test_now: false } },
                { path: '/api/projects/1/alerts/1/', body: { enabled: false } },
            ])
        )
        expect(logic.values.keep).toEqual(resources.map((resource) => resource.id))
        await expectLogic(logic, () => logic.actions.setKeep(subscription.id, true)).toFinishAllListeners()
        expect(updates.at(-1)).toEqual({
            path: '/api/projects/1/subscriptions/1/',
            body: { enabled: true, send_test_now: false },
        })
        await expectLogic(logic, () => logic.actions.remove()).toDispatchActions(['removeSuccess'])
    })

    it.each([
        { mcp: 'none', keys: 'none', label: null },
        { mcp: 'some', keys: 'none', label: 'I understand the MCP connections above will stop working.' },
        { mcp: 'none', keys: 'some', label: 'I understand the API keys above will stop working.' },
        { mcp: 'some', keys: 'some', label: 'I understand the MCP connections and API keys above will stop working.' },
        { mcp: 'error', keys: 'none', label: 'I understand the MCP connections above will stop working.' },
        { mcp: 'none', keys: 'error', label: 'I understand the API keys above will stop working.' },
    ])('asks to confirm lost access when mcp=$mcp and keys=$keys', async ({ mcp, keys, label }) => {
        useMocks({
            get: {
                '/api/organizations/:organization/members/:user/offboarding_preview/': () =>
                    mcp === 'error'
                        ? [500, { detail: 'Review unavailable' }]
                        : [200, mcp === 'some' ? [connection] : []],
                '/api/organizations/:organization/members/:user/scoped_api_keys/': () =>
                    keys === 'error' ? [500, { detail: 'Keys unavailable' }] : [200, keysResponse(keys === 'some')],
            },
        })
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toFinishAllListeners()
        await expectLogic(membersLogic).toFinishAllListeners()
        expect(logic.values.acknowledgementLabel).toEqual(label)
        expect(logic.values.removeDisabledReason).toEqual(
            label ? 'Confirm you understand what will stop working' : null
        )
        logic.actions.setAcknowledged(true)
        expect(logic.values.removeDisabledReason).toBeNull()
        logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)
        expect(logic.values.acknowledged).toBe(false)
    })

    it('blocks removal and hides the confirmation until the API key check finishes', async () => {
        let releaseKeys = (): void => {}
        const keysReleased = new Promise<void>((resolve) => {
            releaseKeys = resolve
        })
        useMocks({
            get: {
                '/api/organizations/:organization/members/:user/offboarding_preview/': [connection],
                '/api/organizations/:organization/members/:user/scoped_api_keys/': async () => {
                    await keysReleased
                    return [200, keysResponse(true)]
                },
            },
        })
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toDispatchActions([
            'loadResourcesSuccess',
        ])
        expect(logic.values.acknowledgementLabel).toBeNull()
        expect(logic.values.removeDisabledReason).toEqual('Checking shared resources and API keys…')
        await expectLogic(logic, () => logic.actions.remove()).toDispatchActions(['removeSuccess'])
        expect(submitted).toEqual([])

        releaseKeys()
        await expectLogic(membersLogic).toDispatchActions(['loadMemberScopedApiKeysSuccess'])
        expect(logic.values.acknowledgementLabel).toEqual(
            'I understand the MCP connections and API keys above will stop working.'
        )
        logic.actions.setAcknowledged(true)
        await expectLogic(logic, () => logic.actions.remove()).toDispatchActions(['removeSuccess'])
        expect(submitted).toEqual(['remove'])
    })

    it('ignores a slower API key response for a member opened earlier', async () => {
        const otherMember = {
            ...MOCK_SECOND_ORGANIZATION_MEMBER,
            user: { ...MOCK_SECOND_ORGANIZATION_MEMBER.user, uuid: 'other-member-uuid' },
        }
        let releaseFirstMemberKeys = (): void => {}
        const firstMemberKeysReleased = new Promise<void>((resolve) => {
            releaseFirstMemberKeys = resolve
        })
        useMocks({
            get: {
                '/api/organizations/:organization/members/:user/offboarding_preview/': [],
                '/api/organizations/:organization/members/:user/scoped_api_keys/': async ({ params }) => {
                    if (params.user === otherMember.user.uuid) {
                        return [200, keysResponse(true)]
                    }
                    await firstMemberKeysReleased
                    return [200, keysResponse(false)]
                },
            },
        })
        logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)
        logic.actions.close()
        await expectLogic(membersLogic, () => logic.actions.open(otherMember)).toDispatchActions([
            'loadMemberScopedApiKeysSuccess',
        ])
        releaseFirstMemberKeys()
        await expectLogic(membersLogic).toFinishAllListeners()
        expect(logic.values.acknowledgementLabel).toEqual('I understand the API keys above will stop working.')
    })

    it('skips the resource review when leaving the organization yourself', async () => {
        useMocks({ get: { '/api/organizations/:organization/members/:user/offboarding_preview/': [] } })
        await expectLogic(logic, () => logic.actions.open(MOCK_DEFAULT_ORGANIZATION_MEMBER)).toFinishAllListeners()
        expect(logic.values.resources).toEqual([])
        expect(logic.values.keep).toEqual([])
        await expectLogic(logic, () => logic.actions.remove()).toDispatchActions(['removeSuccess'])
        expect(submitted).toEqual(['remove'])
    })

    it('allows retry after the resource review fails', async () => {
        useMocks({
            get: {
                '/api/organizations/:organization/members/:user/offboarding_preview/': () => [
                    500,
                    { detail: 'Review unavailable' },
                ],
            },
        })
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toDispatchActions([
            'loadResourcesFailure',
        ])
        expect(logic.values.loadError).toBeTruthy()
        logic.actions.setAcknowledged(true)
        useMocks({ get: { '/api/organizations/:organization/members/:user/offboarding_preview/': resources } })
        await expectLogic(logic, () => logic.actions.loadResources()).toDispatchActions(['loadResourcesSuccess'])
        expect(logic.values.loadError).toBeNull()
        expect(logic.values.acknowledged).toBe(false)
    })
    it('allows removal when the resource review fails', async () => {
        useMocks({
            get: {
                '/api/organizations/:organization/members/:user/offboarding_preview/': () => [
                    500,
                    { detail: 'Review unavailable' },
                ],
            },
        })
        await expectLogic(logic, () => logic.actions.open(MOCK_SECOND_ORGANIZATION_MEMBER)).toDispatchActions([
            'loadResourcesFailure',
        ])
        await expectLogic(membersLogic).toFinishAllListeners()
        logic.actions.setAcknowledged(true)
        await expectLogic(logic, () => logic.actions.remove()).toDispatchActions(['removeSuccess'])
        expect(submitted).toEqual(['remove'])
    })
})
