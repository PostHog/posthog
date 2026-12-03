import { describe, expect, it, vi } from 'vitest'

import { GENERATED_TOOLS } from '@/tools/generated/signals'
import type { Context } from '@/tools/types'

const CONFIG_ID = '0199b000-0000-7000-8000-000000000001'
const REPORT_ID = '0199c000-0000-7000-8000-000000000001'
const SKILL_NAME = 'signals-scout-example'

function contextFor(response: unknown): Context {
    return {
        api: {
            request: vi.fn().mockResolvedValue(response),
            getProjectBaseUrl: (projectId: string) => `https://us.posthog.com/project/${projectId}`,
        },
        stateManager: { getProjectId: async () => '42' },
    } as unknown as Context
}

describe('Signals tool links', () => {
    it.each([
        {
            name: 'scout-config-update',
            input: { id: CONFIG_ID, enabled: true },
            response: { id: CONFIG_ID, skill_name: SKILL_NAME },
            url: `https://us.posthog.com/project/42/inbox/scouts/${SKILL_NAME}`,
        },
        {
            name: 'signals-scout-config-update',
            input: { id: CONFIG_ID, enabled: true },
            response: { id: CONFIG_ID, skill_name: SKILL_NAME },
            url: `https://us.posthog.com/project/42/inbox/scouts/${SKILL_NAME}`,
        },
        {
            name: 'scout-config-retrieve',
            input: { id: CONFIG_ID },
            response: { id: CONFIG_ID, skill_name: SKILL_NAME },
            url: `https://us.posthog.com/project/42/inbox/scouts/${SKILL_NAME}`,
        },
        {
            name: 'inbox-reports-retrieve',
            input: { id: REPORT_ID },
            response: { id: REPORT_ID },
            url: `https://us.posthog.com/project/42/inbox/${REPORT_ID}`,
        },
    ])('$name links to $url', async ({ name, input, response, url }) => {
        const tool = GENERATED_TOOLS[name]!()

        const result = await tool.handler(contextFor(response), tool.schema.parse(input))

        expect(result).toMatchObject({ _posthogUrl: url })
    })
})
