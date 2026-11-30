import { describe, expect, it, vi } from 'vitest'

import { GENERATED_TOOLS } from '@/tools/generated/error_tracking'
import type { Context } from '@/tools/types'

const releaseId = '00000000-0000-4000-8000-000000000001'
const git = { commit_id: 'abc123', branch: 'main', repo_name: 'example-app' }
const release = {
    id: releaseId,
    metadata: { git: { ...git, remote_url: 'https://example.com/example-app.git' }, build: { number: 42 } },
}

describe('Generated error tracking release tools', () => {
    it.each([
        ['error-tracking-releases-list', true],
        ['error-tracking-releases-retrieve', false],
    ])('%s returns only the supported Git metadata', async (name, isList) => {
        const response = isList ? { count: 1, next: null, previous: null, results: [release] } : release
        const context = {
            api: {
                request: vi.fn().mockResolvedValue(response),
                getProjectBaseUrl: (projectId: string) => `https://us.posthog.com/project/${projectId}`,
            },
            stateManager: { getProjectId: async () => '42' },
        } as unknown as Context
        const tool = GENERATED_TOOLS[name]!()
        const result = await tool.handler(context, tool.schema.parse(isList ? {} : { id: releaseId }))
        const expectedRelease = { id: releaseId, metadata: { git } }

        if (isList) {
            expect((result as { results: unknown[] }).results).toEqual([expectedRelease])
        } else {
            expect(result).toEqual(expectedRelease)
        }
    })
})
