import { afterEach, describe, expect, it, vi } from 'vitest'

import errorTrackingIssueReportsHooks, {
    INBOX_REPORTS_NOTE,
    INBOX_REPORTS_TIMEOUT_MS,
} from '@/tools/signals/errorTrackingIssueReportsHooks'
import type { Context } from '@/tools/types'

const ISSUE_ID = '01a2186b-0000-4000-8000-000000000001'
const REPORT_ID = '01a2186b-0000-4000-8000-0000000000a1'
const ISSUE = { id: ISSUE_ID, name: 'TypeError' }

function contextWith(
    request: () => Promise<unknown>,
    inboxNudgeShown: boolean | undefined
): { context: Context; request: ReturnType<typeof vi.fn> } {
    const requestMock = vi.fn(request)
    const context = {
        stateManager: { getProjectId: async () => '7' },
        api: { request: requestMock },
        inboxNudgeShown,
    } as unknown as Context
    return { context, request: requestMock }
}

describe('errorTrackingIssueReportsHooks.afterResponse', () => {
    afterEach(() => {
        vi.useRealTimers()
    })

    it.each([
        { name: 'the issue read', params: { issueId: ISSUE_ID } },
        { name: 'the first page of events', params: { issueId: ISSUE_ID, offset: 0 } },
    ])('adds the reports that reference the issue to $name', async ({ params }) => {
        const { context, request } = contextWith(async () => ({ report_ids: [REPORT_ID] }), true)

        const result = await errorTrackingIssueReportsHooks.afterResponse(context, params, ISSUE)

        expect(request).toHaveBeenCalledWith({
            method: 'GET',
            path: '/api/projects/7/signals/reports/for_error_tracking_issue/',
            query: { issue_id: ISSUE_ID },
            signal: expect.any(AbortSignal),
        })
        expect(result).toEqual({ ...ISSUE, inbox_report_ids: [REPORT_ID], inbox_reports_note: INBOX_REPORTS_NOTE })
    })

    it.each([
        { name: 'the inbox line is not shown', shown: false, offset: 0 },
        { name: 'the context does not say', shown: undefined, offset: 0 },
        { name: 'a later page of events', shown: true, offset: 20 },
    ])('skips the lookup when $name', async ({ shown, offset }) => {
        const { context, request } = contextWith(async () => ({ report_ids: [REPORT_ID] }), shown)

        await expect(
            errorTrackingIssueReportsHooks.afterResponse(context, { issueId: ISSUE_ID, offset }, ISSUE)
        ).resolves.toBe(ISSUE)
        expect(request).not.toHaveBeenCalled()
    })

    it.each([
        { name: 'no report references the issue', request: async () => ({ report_ids: [] }) },
        {
            name: 'the lookup fails',
            request: async () => {
                throw new Error('Query has hit the max execution time before completing.')
            },
        },
    ])('returns the read unchanged when $name', async ({ request }) => {
        const { context } = contextWith(request, true)

        await expect(errorTrackingIssueReportsHooks.afterResponse(context, { issueId: ISSUE_ID }, ISSUE)).resolves.toBe(
            ISSUE
        )
    })

    it('returns the read unchanged and cancels the lookup when it outlasts the timeout', async () => {
        vi.useFakeTimers()
        const { context, request } = contextWith(() => new Promise(() => {}), true)

        const result = errorTrackingIssueReportsHooks.afterResponse(context, { issueId: ISSUE_ID }, ISSUE)
        await vi.advanceTimersByTimeAsync(INBOX_REPORTS_TIMEOUT_MS)

        await expect(result).resolves.toBe(ISSUE)
        expect(request.mock.calls[0]![0].signal.aborted).toBe(true)
    })
})
