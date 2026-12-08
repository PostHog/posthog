import { expectLogic } from 'kea-test-utils'

import { teamLogic } from 'scenes/teamLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { ErrorTrackingIssueFilter, EventPropertyFilter, PropertyFilterType, PropertyOperator } from '~/types'

import { ErrorTrackingPlatformAlertConfigurationCreateApi } from 'products/alerts_platform/frontend/generated/api.schemas'

import { ERROR_TRACKING_DESTINATION_TYPES } from './errorTrackingAlertDestinations'
import { errorTrackingAlertDestinationsLogic } from './errorTrackingAlertDestinationsLogic'
import { errorTrackingAlertEditorLogic } from './errorTrackingAlertEditorLogic'
import { ISSUE_ALERT } from './errorTrackingAlertFixture'
import { errorTrackingPlatformAlertsLogic } from './errorTrackingPlatformAlertsLogic'

describe('Error tracking alert creation', () => {
    it.each([true, false])('keeps failed destinations when saving an existing alert (rename: %s)', async (rename) => {
        const destinationRequests: string[] = []
        let updates = 0
        let creates = 0
        useMocks({
            get: {
                '/api/projects/:team_id/integrations/': { results: [] },
                '/api/projects/:team_id/platform_alerts/': {
                    count: 1,
                    next: null,
                    previous: null,
                    results: [ISSUE_ALERT],
                },
                '/api/projects/:team_id/platform_alerts/:alert_id/destinations/': [],
            },
            patch: {
                '/api/projects/:team_id/platform_alerts/:alert_id/': () => {
                    updates++
                    return [200, { ...ISSUE_ALERT, name: 'Renamed alert' }]
                },
            },
            post: {
                '/api/projects/:team_id/platform_alerts/': () => {
                    creates++
                    return [201, ISSUE_ALERT]
                },
                '/api/projects/:team_id/platform_alerts/:alert_id/destinations/': async ({ request }) => {
                    const { webhook_url } = (await request.json()) as { webhook_url: string }
                    destinationRequests.push(webhook_url)
                    return destinationRequests.length < 3
                        ? [400, { detail: 'Destination unavailable' }]
                        : [
                              201,
                              {
                                  id: '0192a5b0-0000-7000-8000-000000000003',
                                  type: 'webhook',
                                  enabled: true,
                                  event_kinds: [],
                                  webhook_url: new URL(webhook_url).origin,
                              },
                          ]
                },
            },
        })
        initKeaTests()
        const projectId = String(teamLogic.values.currentTeamId)
        const list = errorTrackingPlatformAlertsLogic({ projectId })
        const editor = errorTrackingAlertEditorLogic({ projectId, alert: ISSUE_ALERT })
        const destinations = errorTrackingAlertDestinationsLogic({ projectId, alertId: ISSUE_ALERT.id })
        const cleanup = [list.mount(), editor.mount(), destinations.mount()]

        try {
            await expectLogic(list).toFinishAllListeners()
            await expectLogic(destinations).toFinishAllListeners()
            list.actions.openEditor(ISSUE_ALERT)
            destinations.actions.setDestinationType('webhook')
            destinations.actions.setDestinationUrl('https://example.com/alerts')
            await expectLogic(destinations, () => destinations.actions.addDestination()).toFinishAllListeners()
            expect(destinations.values.pendingDestinations).toHaveLength(1)
            if (rename) {
                editor.actions.setAlertFormValue('name', 'Renamed alert')
            }

            await expectLogic(editor, () => editor.actions.submitAlertForm()).toFinishAllListeners()
            expect(list.values.modal).toEqual({ kind: 'editor', alert: ISSUE_ALERT })
            expect(editor.values.saveError).toContain('some destinations were not added')
            expect(destinations.values.pendingDestinations).toHaveLength(1)
            expect(updates).toBe(rename ? 1 : 0)

            await expectLogic(editor, () => editor.actions.submitAlertForm()).toFinishAllListeners()
            expect(list.values.modal).toBeNull()
            expect(destinations.values.pendingDestinations).toEqual([])
            expect(destinations.values.destinations).toHaveLength(1)
            expect(destinationRequests).toEqual(Array(3).fill('https://example.com/alerts'))
            expect(creates).toBe(0)
        } finally {
            cleanup.reverse().forEach((unmount) => unmount())
        }
    })

    it('retries only failed destinations without creating another alert', async () => {
        const payloads: ErrorTrackingPlatformAlertConfigurationCreateApi[] = []
        const destinationRequests: string[] = []
        let hasSavedDestination = false
        useMocks({
            get: {
                '/api/projects/:team_id/integrations/': { results: [] },
                '/api/projects/:team_id/platform_alerts/': () => [
                    200,
                    {
                        count: payloads.length,
                        next: null,
                        previous: null,
                        results: payloads.length
                            ? [{ ...ISSUE_ALERT, destination_types: hasSavedDestination ? ['webhook'] : [] }]
                            : [],
                    },
                ],
            },
            post: {
                '/api/projects/:team_id/platform_alerts/': async ({ request }) => {
                    payloads.push((await request.json()) as ErrorTrackingPlatformAlertConfigurationCreateApi)
                    return [201, ISSUE_ALERT]
                },
                '/api/projects/:team_id/platform_alerts/:alert_id/destinations/': async ({ params, request }) => {
                    const { webhook_url } = (await request.json()) as { webhook_url: string }
                    destinationRequests.push(`${params.alert_id}:${webhook_url}`)
                    if (destinationRequests.length === 2) {
                        return [400, { detail: 'Could not connect' }]
                    }
                    hasSavedDestination = true
                    return [
                        201,
                        {
                            id: `0192a5b0-0000-7000-8000-00000000000${destinationRequests.length}`,
                            type: 'webhook',
                            enabled: true,
                            event_kinds: [],
                            webhook_url: new URL(webhook_url).origin,
                        },
                    ]
                },
            },
        })
        initKeaTests()
        expect(ERROR_TRACKING_DESTINATION_TYPES.map(({ value }) => value)).toEqual([
            'slack',
            'teams',
            'discord',
            'webhook',
        ])
        const projectId = String(teamLogic.values.currentTeamId)
        const list = errorTrackingPlatformAlertsLogic({ projectId })
        const editor = errorTrackingAlertEditorLogic({ projectId, alert: null })
        const destinations = errorTrackingAlertDestinationsLogic({ projectId })
        const cleanup = [list.mount(), editor.mount(), destinations.mount()]

        try {
            await expectLogic(list).toFinishAllListeners()
            const properties: EventPropertyFilter[] = [
                {
                    type: PropertyFilterType.Event,
                    key: 'service',
                    operator: PropertyOperator.Exact,
                    value: ['checkout'],
                },
            ]
            const issueFilter: ErrorTrackingIssueFilter = {
                type: PropertyFilterType.ErrorTrackingIssue,
                key: 'severity',
                operator: PropertyOperator.Exact,
                value: ['high'],
            }
            list.actions.openEditor(null)
            editor.actions.setAlertFormValues({
                name: ' Checkout issue changes ',
                cooldownMinutes: 10,
                properties: [issueFilter, ...properties],
            })
            expect(editor.values.alertForm.triggers).toEqual([
                'issue_created',
                'issue_reopened',
                'issue_assigned',
                'issue_spiking',
            ])
            editor.actions.setTrigger('issue_reopened', false)

            destinations.actions.addPendingDestination({
                type: 'webhook',
                webhook_url: 'https://first.example.com/alerts',
            })
            destinations.actions.addPendingDestination({
                type: 'webhook',
                webhook_url: 'https://second.example.com/alerts',
            })

            await expectLogic(editor, () => editor.actions.submitAlertForm()).toFinishAllListeners()
            await expectLogic(list).toFinishAllListeners()
            expect(list.values.alerts?.map(({ id, destination_types }) => ({ id, destination_types }))).toEqual([
                { id: ISSUE_ALERT.id, destination_types: ['webhook'] },
            ])
            expect(editor.values.saveError).toContain('some destinations were not added')
            expect(list.values.modal).toEqual({ kind: 'editor', alert: null })

            await expectLogic(editor, () => editor.actions.submitAlertForm()).toFinishAllListeners()
            expect(list.values.modal).toBeNull()
            expect(payloads).toEqual([
                {
                    source_kind: 'error_tracking',
                    name: 'Checkout issue changes',
                    enabled: true,
                    source_config: {
                        condition: { triggers: ['issue_created', 'issue_assigned', 'issue_spiking'] },
                        filters: {
                            properties: [{ ...issueFilter, type: PropertyFilterType.Event }, ...properties],
                        },
                    },
                    grouping: { mode: 'by_result_labels', keys: ['issue_id'] },
                    cooldown_minutes: 10,
                    evaluation_periods: 1,
                    datapoints_to_alarm: 1,
                },
            ])
            expect(destinationRequests).toEqual([
                `${ISSUE_ALERT.id}:https://first.example.com/alerts`,
                `${ISSUE_ALERT.id}:https://second.example.com/alerts`,
                `${ISSUE_ALERT.id}:https://second.example.com/alerts`,
            ])
        } finally {
            cleanup.reverse().forEach((unmount) => unmount())
        }
    })
})
