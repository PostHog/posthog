import { describe, expect, it, vi } from 'vitest'

import { GENERATED_TOOLS } from '@/tools/generated/error_tracking'
import type { Context } from '@/tools/types'

const releaseId = '00000000-0000-4000-8000-000000000001'
const metadata = {
    git: {
        commit_id: 'abc123',
        branch: 'main',
        repo_name: 'example-app',
    },
    build: { number: 42 },
}

describe('Generated error tracking release tools', () => {
    it.each([
        ['error-tracking-releases-list', true],
        ['error-tracking-releases-retrieve', false],
    ] as const)('%s omits the Git remote URL and keeps other metadata', async (name, isList) => {
        const release = {
            id: releaseId,
            team_id: 42,
            metadata: {
                ...metadata,
                git: { ...metadata.git, remote_url: 'https://example.com/example-app.git' },
            },
        }
        const response = isList ? { count: 1, next: null, previous: null, results: [release] } : release
        const context = {
            api: {
                request: vi.fn().mockResolvedValue(structuredClone(response)),
                getProjectBaseUrl: (projectId: string) => `https://us.posthog.com/project/${projectId}`,
            },
            stateManager: { getProjectId: async () => '42' },
        } as unknown as Context
        const tool = GENERATED_TOOLS[name]!()
        const result = await tool.handler(context, tool.schema.parse(isList ? {} : { id: releaseId }))
        const expectedRelease = { id: releaseId, metadata }

        if (isList) {
            expect((result as { results: unknown[] }).results).toEqual([expectedRelease])
        } else {
            expect(result).toEqual(expectedRelease)
        }
    })
})
