import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { resumeKeaLoadersErrors, silenceKeaLoadersErrors } from '~/initKea'
import { initKeaTests } from '~/test/init'

import { platformAlertsDestinationsCreate, platformAlertsDestinationsList } from '../generated/api'
import {
    PlatformAlertConfigurationSourceKindEnumApi,
    PlatformAlertDestinationTypeEnumApi,
} from '../generated/api.schemas'
import { platformAlertsLogic } from '../platformAlertsLogic'
import { AlertDestinationEntry, MAX_DESTINATIONS_PER_ALERT } from './platformAlertDestinations'
import { platformAlertDestinationsLogic } from './platformAlertDestinationsLogic'

jest.mock('posthog-js')
jest.mock('../generated/api', () => ({
    platformAlertsDestinationsList: jest.fn(),
    platformAlertsDestinationsCreate: jest.fn(),
    platformAlertsDestinationsDeleteCreate: jest.fn(),
}))
jest.mock('lib/lemon-ui/LemonToast/LemonToast', () => ({
    lemonToast: { success: jest.fn(), error: jest.fn() },
}))

const mockList = platformAlertsDestinationsList as jest.MockedFunction<typeof platformAlertsDestinationsList>
const mockCreate = platformAlertsDestinationsCreate as jest.MockedFunction<typeof platformAlertsDestinationsCreate>

describe('platformAlertDestinationsLogic', () => {
    let logic: ReturnType<typeof platformAlertDestinationsLogic.build>

    beforeEach(() => {
        initKeaTests()
        mockList.mockReset()
        logic = platformAlertDestinationsLogic({
            sourceKind: PlatformAlertConfigurationSourceKindEnumApi.ErrorTracking,
        })
        logic.mount()
    })

    it('stops taking pending destinations at the API limit', async () => {
        logic.actions.setSelectedType(PlatformAlertDestinationTypeEnumApi.Webhook)
        for (let i = 0; i <= MAX_DESTINATIONS_PER_ALERT; i++) {
            logic.actions.setWebhookUrl('https://hooks.example.com/alert')
            logic.actions.addSelectedDestination()
            await expectLogic(logic).toFinishAllListeners()
        }

        expect(logic.values.pendingDestinations).toHaveLength(MAX_DESTINATIONS_PER_ALERT)
        expect(logic.values.addDisabledReason).toContain(`at most ${MAX_DESTINATIONS_PER_ALERT}`)
    })

    it('takes more destinations when the routes set no cap', async () => {
        const uncapped = platformAlertDestinationsLogic({
            sourceKind: 'logs',
            api: { list: jest.fn(), create: jest.fn(), remove: jest.fn() },
        })
        uncapped.mount()
        uncapped.actions.setSelectedType(PlatformAlertDestinationTypeEnumApi.Webhook)
        for (let i = 0; i <= MAX_DESTINATIONS_PER_ALERT; i++) {
            uncapped.actions.setWebhookUrl(`https://hooks.example.com/alert-${i}`)
            uncapped.actions.addSelectedDestination()
            await expectLogic(uncapped).toFinishAllListeners()
        }

        expect(uncapped.values.pendingDestinations).toHaveLength(MAX_DESTINATIONS_PER_ALERT + 1)
    })

    it('queues a PagerDuty destination with its incident settings', async () => {
        logic.actions.setSelectedType(PlatformAlertDestinationTypeEnumApi.Pagerduty)
        logic.actions.setPagerDutyRoutingKey(' abcdefghijklmnopqrstuvwxyz012345 ')
        logic.actions.setPagerDutySeverity('warning')
        logic.actions.setPagerDutyRegion('eu')
        logic.actions.addSelectedDestination()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.pendingDestinations).toEqual([
            {
                type: 'pagerduty',
                pagerduty_routing_key: 'abcdefghijklmnopqrstuvwxyz012345',
                pagerduty_severity: 'warning',
                pagerduty_region: 'eu',
            },
        ])
    })

    it.each([
        [PlatformAlertDestinationTypeEnumApi.Discord, 'https://example.com/hook', 'Discord webhook URL'],
        [PlatformAlertDestinationTypeEnumApi.Teams, 'https://example.com/hook', 'Teams workflow'],
        [PlatformAlertDestinationTypeEnumApi.Webhook, 'http://example.com/hook', 'https URL'],
        [PlatformAlertDestinationTypeEnumApi.Discord, 'https://discord.com/api/webhooks/1/abc', undefined],
        [
            PlatformAlertDestinationTypeEnumApi.Discord,
            'https://discord.com:8443/api/webhooks/1/abc',
            'Discord webhook URL',
        ],
        [PlatformAlertDestinationTypeEnumApi.Webhook, 'https://example.com:8443/hook', undefined],
        [
            PlatformAlertDestinationTypeEnumApi.Teams,
            'https://prod-01.westus.logic.azure.com/workflows/abc/triggers/manual/paths/invoke?sig=x',
            undefined,
        ],
    ])('checks a %s URL %s as the API would', (type, url, expectedError) => {
        logic.actions.setSelectedType(type)
        logic.actions.setWebhookUrl(url)

        expect(logic.values.addDisabledReason ?? null).toEqual(
            expectedError ? expect.stringContaining(expectedError) : null
        )
    })

    it('queues email recipients by member and role ID', async () => {
        const roleId = '0192a5b0-0000-7000-8000-000000000001'
        logic.actions.setSelectedType(PlatformAlertDestinationTypeEnumApi.Email)
        logic.actions.setEmailUserIds([10])
        logic.actions.setEmailRoleIds([roleId])
        logic.actions.addSelectedDestination()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.pendingDestinations).toEqual([
            { type: 'email', email_user_ids: [10], email_role_ids: [roleId] },
        ])
        expect(logic.values.emailUserIds).toEqual([])
        expect(logic.values.emailRoleIds).toEqual([])
    })

    it.each([
        [[], [], 'Choose at least one project member or organization role.'],
        [
            Array.from({ length: 20 }, (_, i) => i + 1),
            ['0192a5b0-0000-7000-8000-000000000001'],
            'Choose at most 20 members and roles in total.',
        ],
    ])('rejects invalid email recipient selections', async (userIds, roleIds, error) => {
        logic.actions.setSelectedType(PlatformAlertDestinationTypeEnumApi.Email)
        logic.actions.setEmailUserIds(userIds)
        logic.actions.setEmailRoleIds(roleIds)
        logic.actions.addSelectedDestination()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.addDisabledReason).toContain(error)
        expect(logic.values.pendingDestinations).toEqual([])
    })

    it('queues in-app recipients by member and role ID', async () => {
        const roleId = '0192a5b0-0000-7000-8000-000000000001'
        logic.actions.setSelectedType(PlatformAlertDestinationTypeEnumApi.InApp)
        logic.actions.setInAppUserIds([10, 42])
        logic.actions.setInAppRoleIds([roleId])
        logic.actions.addSelectedDestination()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.pendingDestinations).toEqual([
            { type: 'in_app', in_app_user_ids: [10, 42], in_app_role_ids: [roleId] },
        ])
        expect(logic.values.inAppUserIds).toEqual([])
        expect(logic.values.inAppRoleIds).toEqual([])
    })

    it.each([
        [[], [], 'Choose at least one project member or organization role.'],
        [Array.from({ length: 21 }, (_, i) => i + 1), [], 'Choose at most 20 members and roles in total.'],
        [
            Array.from({ length: 20 }, (_, i) => i + 1),
            ['0192a5b0-0000-7000-8000-000000000001'],
            'Choose at most 20 members and roles in total.',
        ],
    ] as const)('does not add an in-app destination with recipients %j', async (userIds, roleIds, error) => {
        logic.actions.setSelectedType(PlatformAlertDestinationTypeEnumApi.InApp)
        logic.actions.setInAppUserIds([...userIds])
        logic.actions.setInAppRoleIds([...roleIds])
        logic.actions.addSelectedDestination()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.addDisabledReason).toBe(error)
        expect(logic.values.pendingDestinations).toEqual([])
    })

    it.each([
        [
            'a legacy API',
            PlatformAlertConfigurationSourceKindEnumApi.ErrorTracking,
            { list: jest.fn().mockResolvedValue([]), create: jest.fn(), remove: jest.fn() },
        ],
        ['another native source', PlatformAlertConfigurationSourceKindEnumApi.Traces, undefined],
    ] as const)('does not queue native email destinations for %s', async (_name, sourceKind, api) => {
        const unsupported = platformAlertDestinationsLogic({ sourceKind, api, alertId: 'existing-alert' })
        mockList.mockResolvedValueOnce([])
        unsupported.mount()
        unsupported.actions.setSelectedType(PlatformAlertDestinationTypeEnumApi.Email)
        unsupported.actions.setEmailUserIds([10])
        unsupported.actions.addSelectedDestination()
        await expectLogic(unsupported).toFinishAllListeners()

        expect(unsupported.values.addDisabledReason).toContain('not supported')
        expect(unsupported.values.pendingDestinations).toEqual([])
    })

    it('does not send a destination removed while an earlier one is saving', async () => {
        let releaseFirst: () => void = () => {}
        mockCreate.mockReset()
        mockCreate.mockImplementationOnce(() => new Promise((resolve) => (releaseFirst = () => resolve({} as never))))
        logic.actions.setSelectedType(PlatformAlertDestinationTypeEnumApi.Webhook)
        for (const url of ['https://hooks.example.com/first', 'https://hooks.example.com/second']) {
            logic.actions.setWebhookUrl(url)
            logic.actions.addSelectedDestination()
        }

        const saving = logic.asyncActions.createPendingDestinations('alert-1')
        logic.actions.removePendingDestination(1)
        releaseFirst()
        await saving

        expect(mockCreate.mock.calls.map(([, , body]) => body.webhook_url)).toEqual(['https://hooks.example.com/first'])
        expect(logic.values.pendingDestinations).toEqual([])
    })

    it('reports a failed load rather than an empty list', async () => {
        silenceKeaLoadersErrors()
        mockList.mockRejectedValueOnce(new Error('boom'))
        const saved = platformAlertDestinationsLogic({ alertId: 'alert-1', sourceKind: 'traces' })
        saved.mount()
        await expectLogic(saved).toFinishAllListeners()
        resumeKeaLoadersErrors()

        expect(saved.values).toMatchObject({ destinations: [], destinationsLoadFailed: true })
    })

    it('reloads the mounted alerts list after a destination is removed', async () => {
        const list = platformAlertsLogic()
        list.mount()
        const destination = { id: 'row-1', type: PlatformAlertDestinationTypeEnumApi.Slack, enabled: true }
        const saved = platformAlertDestinationsLogic({
            alertId: 'alert-1',
            sourceKind: 'metrics',
            api: { list: jest.fn().mockResolvedValue([destination]), create: jest.fn(), remove: jest.fn() },
        })
        saved.mount()
        await expectLogic(list).toDispatchActions(['loadConfigurations'])
        await expectLogic(saved).toFinishAllListeners()

        await expectLogic(list, () => {
            saved.actions.deleteDestination(destination as AlertDestinationEntry)
        }).toDispatchActions(['loadConfigurations'])
    })

    it.each([
        ['opens the message editor for the HogFunctions it returns', 'succeeds', '/editor/hf-1'],
        ['stays on the alert when the route refuses', 'refuses', '/alert'],
        ['stays on the page the person moved to while it ran', 'moves', '/elsewhere'],
    ])('customize %s', async (_name, outcome, expectedPath) => {
        router.actions.push('/alert')
        const destination = { id: 'row-1', type: PlatformAlertDestinationTypeEnumApi.Slack, enabled: true }
        const customize = jest.fn(async () => {
            if (outcome === 'refuses') {
                throw { detail: 'This destination has changed.' }
            }
            if (outcome === 'moves') {
                router.actions.push('/elsewhere')
            }
            return ['hf-1', 'hf-2']
        })
        const saved = platformAlertDestinationsLogic({
            alertId: 'alert-1',
            sourceKind: 'logs',
            api: {
                list: jest.fn().mockResolvedValue([destination]),
                create: jest.fn(),
                remove: jest.fn(),
                customize,
                reset: jest.fn(),
                messageEditorUrl: (_alertId, hogFunctionIds) => `/editor/${hogFunctionIds[0]}`,
            },
        })
        saved.mount()

        saved.actions.customizeDestination(destination as AlertDestinationEntry)
        await expectLogic(saved).toFinishAllListeners()

        expect(customize).toHaveBeenCalledWith(expect.any(String), 'alert-1', destination)
        expect(router.values.location.pathname).toMatch(new RegExp(`${expectedPath}$`))
        expect(saved.values.changingMessageDestinationIds.size).toEqual(0)
    })
})
