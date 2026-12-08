import { describe, expect, it } from 'vitest'

import { PostHogApiError } from '@/lib/errors'
import { GENERATED_TOOLS } from '@/tools/generated/platform_alerts'
import type { Context } from '@/tools/types'

const ALERT_ID = '0192a5b0-0000-7000-8000-000000000001'
const DESTINATION_ID = '0192a5b0-0000-7000-8000-000000000002'
const ALERT_PATH = `/api/projects/42/platform_alerts/${ALERT_ID}/`
type ApiRequest = Parameters<Context['api']['request']>[0]

function contextWith(sourceKind = 'error_tracking', error?: Error): { context: Context; requests: ApiRequest[] } {
    const requests: ApiRequest[] = []
    const context = {
        stateManager: { getProjectId: async () => 42 },
        api: {
            getProjectBaseUrl: () => 'https://example.com/project/42',
            request: async (request: ApiRequest) => {
                requests.push(request)
                if (error) {
                    throw error
                }
                return request.path.endsWith('/destinations/')
                    ? []
                    : { id: ALERT_ID, source_kind: sourceKind, results: [] }
            },
        },
    } as unknown as Context
    return { context, requests }
}

async function invoke(name: string, context: Context, input: unknown): Promise<unknown> {
    const tool = GENERATED_TOOLS[name]!()
    return await tool.handler(context, tool.schema.parse(input))
}

describe('Error tracking platform alert tools', () => {
    it.each([undefined, 20])('creates an issue-grouped native configuration (filter count: %s)', async (count) => {
        const sourceConfig = {
            condition: { triggers: ['issue_created', 'issue_assigned', 'issue_spiking'] },
            ...(count === undefined
                ? {}
                : {
                      filters: {
                          properties: Array.from({ length: count }, () => ({
                              key: 'service',
                              type: 'event',
                              operator: 'exact',
                              value: 'checkout',
                          })),
                      },
                  }),
        }
        const { context, requests } = contextWith()
        await invoke('error-tracking-platform-alerts-create', context, {
            name: 'Production issue changes',
            source_config: sourceConfig,
            project_id: 'other-project',
        })
        expect(requests).toEqual([
            {
                method: 'POST',
                path: '/api/projects/42/platform_alerts/',
                body: {
                    source_kind: 'error_tracking',
                    name: 'Production issue changes',
                    source_config: sourceConfig,
                    grouping: { mode: 'by_result_labels', keys: ['issue_id'] },
                },
            },
        ])
    })

    it('lists only Error tracking configurations and preserves pagination', async () => {
        const { context, requests } = contextWith()
        await invoke('error-tracking-platform-alerts-list', context, { limit: 20, offset: 40 })
        expect(requests).toEqual([
            {
                method: 'GET',
                path: '/api/projects/42/platform_alerts/',
                query: { source_kind: 'error_tracking', limit: 20, offset: 40 },
            },
        ])
    })

    it.each([
        ['condition key', { condition: { triggers: ['issue_created'], events: [] } }],
        [
            'legacy filters',
            { condition: { triggers: ['issue_created'] }, filters: { events: [{ id: 'legacy-event' }] } },
        ],
        [
            'misspelled filters',
            {
                condition: { triggers: ['issue_created'] },
                filters: { properites: [{ key: 'service', value: 'checkout' }] },
            },
        ],
        ['misplaced filters', { condition: { triggers: ['issue_created'] }, properties: [] }],
        [
            'too many filters',
            {
                condition: { triggers: ['issue_created'] },
                filters: {
                    properties: Array.from({ length: 21 }, () => ({
                        key: 'service',
                        type: 'event',
                        operator: 'exact',
                        value: 'checkout',
                    })),
                },
            },
        ],
        [
            'large config',
            {
                condition: { triggers: ['issue_created'] },
                filters: {
                    properties: [{ key: 'service', type: 'event', operator: 'exact', value: 'a'.repeat(32768) }],
                },
            },
        ],
        [
            'large UTF-8 config',
            {
                condition: { triggers: ['issue_created'] },
                filters: {
                    properties: [{ key: 'service', type: 'event', operator: 'exact', value: '😀'.repeat(8192) }],
                },
            },
        ],
    ])('refuses invalid configuration before making requests: %s', async (_label, sourceConfig) => {
        for (const name of ['error-tracking-platform-alerts-create', 'error-tracking-platform-alerts-partial-update']) {
            const { context, requests } = contextWith()
            await expect(
                invoke(name, context, { id: ALERT_ID, name: 'Production issues', source_config: sourceConfig })
            ).rejects.toThrow()
            expect(requests).toEqual([])
        }
    })

    it.each([true, false])('sets enabled=%s without replacing triggers or filters', async (enabled) => {
        const { context, requests } = contextWith()
        await invoke('error-tracking-platform-alerts-partial-update', context, { id: ALERT_ID, enabled })
        expect(requests).toEqual([
            { method: 'GET', path: ALERT_PATH },
            { method: 'PATCH', path: ALERT_PATH, body: { source_kind: 'error_tracking', enabled } },
        ])
    })

    it.each([
        ['error-tracking-platform-alerts-retrieve', {}],
        ['error-tracking-platform-alerts-delete', {}],
        ['error-tracking-platform-alerts-partial-update', { enabled: true }],
        ['error-tracking-platform-alerts-destinations-list', {}],
        [
            'error-tracking-platform-alerts-destinations-create',
            { type: 'webhook', webhook_url: 'https://example.com/alerts' },
        ],
        ['error-tracking-platform-alerts-destinations-delete', { destination_ids: [DESTINATION_ID] }],
    ])('%s refuses a configuration from another product before exposing or changing it', async (name, input) => {
        const { context, requests } = contextWith('warehouse_source')
        await expect(invoke(name as string, context, { id: ALERT_ID, ...(input as object) })).rejects.toThrow(
            'not an Error tracking platform alert'
        )
        expect(requests).toEqual([
            {
                method: 'GET',
                path: ALERT_PATH,
                ...(name === 'error-tracking-platform-alerts-retrieve' ? { query: {} } : {}),
            },
        ])
    })

    it.each([
        { type: 'slack', slack_workspace_id: 7, slack_channel_id: 'C_FAKE', slack_channel_name: 'on-call' },
        { type: 'webhook', webhook_url: 'https://example.com/hooks/fake-token' },
        { type: 'discord', webhook_url: 'https://discord.com/api/webhooks/fake-id/fake-token' },
        {
            type: 'teams',
            webhook_url: 'https://example.webhook.office.com/webhookb2/fake-id/IncomingWebhook/fake-token',
        },
    ])('adds a $type destination using the native endpoint', async (destination) => {
        const { context, requests } = contextWith()
        await invoke('error-tracking-platform-alerts-destinations-create', context, { id: ALERT_ID, ...destination })
        expect(requests[1]).toEqual({ method: 'POST', path: `${ALERT_PATH}destinations/`, body: destination })
    })

    it('removes only the selected destinations without deleting the configuration', async () => {
        const { context, requests } = contextWith()
        await invoke('error-tracking-platform-alerts-destinations-delete', context, {
            id: ALERT_ID,
            destination_ids: [DESTINATION_ID],
        })
        expect(requests).toEqual([
            { method: 'GET', path: ALERT_PATH },
            { method: 'POST', path: `${ALERT_PATH}destinations/delete/`, body: { destination_ids: [DESTINATION_ID] } },
        ])
    })

    it.each([
        { type: 'email', email: 'person@example.com' },
        { type: 'in_app' },
        { type: 'pagerduty' },
        { type: 'slack' },
        { type: 'webhook', webhook_url: 'not-a-url' },
        { type: 'webhook', webhook_url: 'http://example.com/hooks' },
        { type: 'webhook', webhook_url: 'https://user:fake-password@example.com/hooks' },
    ])('rejects unsupported or incomplete destination input %j before making requests', async (destination) => {
        const { context, requests } = contextWith()
        await expect(
            invoke('error-tracking-platform-alerts-destinations-create', context, { id: ALERT_ID, ...destination })
        ).rejects.toThrow()
        expect(requests).toEqual([])
    })

    it('keeps API authorization failures as errors instead of attempting a mutation', async () => {
        const error = new PostHogApiError({
            status: 403,
            statusText: 'Forbidden',
            body: '',
            url: 'https://example.com',
            method: 'GET',
        })
        const { context, requests } = contextWith('error_tracking', error)
        await expect(
            invoke('error-tracking-platform-alerts-partial-update', context, { id: ALERT_ID, enabled: true })
        ).rejects.toBe(error)
        expect(requests).toEqual([{ method: 'GET', path: ALERT_PATH }])
    })
})
