import { describe, expect, it, vi } from 'vitest'

import { GENERATED_TOOLS } from '@/tools/generated/signals'
import type { Context } from '@/tools/types'

function createMockContext(requestMock: ReturnType<typeof vi.fn>): Context {
    return {
        api: {
            request: requestMock,
            getProjectBaseUrl: (projectId: string) => `https://us.posthog.com/project/${projectId}`,
        } as unknown as Context['api'],
        stateManager: { getProjectId: vi.fn().mockResolvedValue('42') } as unknown as Context['stateManager'],
        env: {} as Context['env'],
        sessionManager: {} as Context['sessionManager'],
        cache: {} as Context['cache'],
        getDistinctId: async () => 'test-distinct-id',
        trackEvent: async () => {},
    }
}

describe('self-driving-status-get response shape', () => {
    it.each([
        {
            name: 'github-optional off',
            github_optional_available: false,
            github_disconnect_id: '11111111-1111-4111-8111-111111111111',
            can_confirm_github_disconnect: false,
        },
        {
            name: 'github-optional on with editor access',
            github_optional_available: true,
            github_disconnect_id: '22222222-2222-4222-8222-222222222222',
            can_confirm_github_disconnect: true,
        },
    ])(
        'keeps disconnect fields and drops unrelated onboarding fields ($name)',
        async ({ github_optional_available, github_disconnect_id, can_confirm_github_disconnect }) => {
            const request = vi.fn().mockResolvedValue({
                completed_at: '2026-10-10T12:00:00Z',
                github_optional_available,
                github_disconnect_id,
                can_confirm_github_disconnect,
                jobs: { scout: 'started', recommendations: 'skipped' },
                first_report: null,
                draft: { step: 'github' },
                setup_default_skills: ['signals-scout-general'],
            })

            const result = (await GENERATED_TOOLS['self-driving-status-get']!().handler(
                createMockContext(request),
                {}
            )) as Record<string, unknown>

            expect(result).toMatchObject({
                completed_at: '2026-10-10T12:00:00Z',
                github_optional_available,
                github_disconnect_id,
                can_confirm_github_disconnect,
                jobs: { scout: 'started', recommendations: 'skipped' },
                first_report: null,
            })
            expect(result).not.toHaveProperty('draft')
            expect(result).not.toHaveProperty('setup_default_skills')
        }
    )
})
