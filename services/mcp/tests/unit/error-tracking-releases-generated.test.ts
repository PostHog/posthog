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

function createContext(response: unknown): Context {
    return {
        api: {
            request: vi.fn().mockResolvedValue(structuredClone(response)),
            getProjectBaseUrl: (projectId: string) => `https://us.posthog.com/project/${projectId}`,
        },
        stateManager: { getProjectId: async () => '42' },
    } as unknown as Context
}

describe('Release responses from generated error tracking tools', () => {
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
        const context = createContext(response)
        const tool = GENERATED_TOOLS[name]!()
        const result = await tool.handler(context, tool.schema.parse(isList ? {} : { id: releaseId }))
        const expectedRelease = { id: releaseId, metadata }

        if (isList) {
            expect((result as { results: unknown[] }).results).toEqual([expectedRelease])
        } else {
            expect(result).toEqual(expectedRelease)
        }
    })

    it.each([
        ['error-tracking-symbol-sets-list', true],
        ['error-tracking-symbol-sets-retrieve', false],
    ] as const)('%s returns only the ID of the linked release', async (name, isList) => {
        const id = '00000000-0000-4000-8000-000000000002'
        const ref = 'example-symbol-set'
        const symbolSet = { id, ref, release: { id: releaseId, version: '1.2.3', team_id: 42, metadata } }
        const response = isList ? { count: 1, next: null, previous: null, results: [symbolSet] } : symbolSet
        const tool = GENERATED_TOOLS[name]!()
        const result = await tool.handler(createContext(response), tool.schema.parse(isList ? {} : { id }))
        const expected = { id, ref, release: { id: releaseId } }

        if (isList) {
            expect((result as { results: unknown[] }).results).toEqual([expected])
        } else {
            expect(result).toEqual(expected)
        }
    })
})
