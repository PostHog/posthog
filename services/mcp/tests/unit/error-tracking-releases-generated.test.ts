import { describe, expect, it, vi } from 'vitest'

import { GENERATED_TOOLS } from '@/tools/generated/error_tracking'
import type { Context } from '@/tools/types'

const releaseId = '00000000-0000-4000-8000-000000000001'
const git = { commit_id: 'abc123', branch: 'main', repo_name: 'example-app', tag: 'v1.2.3' }
const build = { number: 42 }
const cases = [
    ['HTTPS', 'https://example.com/example-app.git', 'https://example.com/example-app.git'],
    [
        'HTTPS with userinfo and a query',
        'https://user:example@example.com/example-app.git?ref=main#build',
        'https://example.com/example-app.git',
    ],
    ['SSH', 'git@example.com:group/example-app.git', 'git@example.com:group/example-app.git'],
    ['unsupported scheme', 'file:///path/to/example-app.git', undefined],
    ['missing remote', undefined, undefined],
] as const

describe.each([
    ['error-tracking-releases-list', true],
    ['error-tracking-releases-retrieve', false],
] as const)('%s', (name, isList) => {
    it.each(cases)('preserves metadata with a %s remote', async (_label, remoteUrl, expectedRemoteUrl) => {
        const release = { id: releaseId, team_id: 42, metadata: { git: { ...git, remote_url: remoteUrl }, build } }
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
        const expectedGit = expectedRemoteUrl === undefined ? git : { ...git, remote_url: expectedRemoteUrl }
        const expectedRelease = { id: releaseId, metadata: { git: expectedGit, build } }

        if (isList) {
            expect((result as { results: unknown[] }).results).toEqual([expectedRelease])
        } else {
            expect(result).toEqual(expectedRelease)
        }
    })
})
