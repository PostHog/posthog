import { parseJSON } from '../../../../common/utils/json-parse'
import { TemplateTester } from '../../test/test-helpers'
import { template } from './linear.template'

describe('linear template', () => {
    const tester = new TemplateTester(template, { executionTimeoutMs: 5000 })

    beforeEach(async () => {
        await tester.beforeEach()
    })

    const baseInputs = {
        linear_workspace: { access_token: 'token' },
        team: 'linear-team-id',
        title: 'TypeError',
        description: 'Something broke',
        posthog_issue_id: 'issue-uuid',
    }

    it.each<[string, string | undefined, string]>([
        [
            'attaches the fingerprint URL when posthog_issue_url is provided',
            'https://us.posthog.com/project/1/error_tracking/fingerprint/fp%2F1',
            'https://us.posthog.com/project/1/error_tracking/fingerprint/fp%2F1',
        ],
        [
            'falls back to the issue-id URL for functions without posthog_issue_url',
            undefined,
            '/error-tracking/issue-uuid',
        ],
    ])('%s', async (_name, posthogIssueUrl, expectedLinkPart) => {
        const createResponse = await tester.invoke({ ...baseInputs, posthog_issue_url: posthogIssueUrl })
        expect(createResponse.error).toBeUndefined()

        const attachmentResponse = await tester.invokeFetchResponse(createResponse.invocation, {
            status: 200,
            body: { data: { issueCreate: { success: true, issue: { identifier: 'LIN-1' } } } },
        })

        expect(attachmentResponse.error).toBeUndefined()
        const attachmentBody = (attachmentResponse.invocation.queueParameters as any).body
        expect(attachmentBody).toContain('attachmentCreate')
        expect(attachmentBody).toContain(expectedLinkPart)
    })

    it('builds the title and description from the event properties, with the stack trace', async () => {
        const { title: _title, description: _description, ...inputs } = baseInputs
        const response = await tester.invoke(inputs, {
            event: {
                properties: {
                    $exception_types: ['RangeError'],
                    $exception_values: ['Invalid Date'],
                    $current_url: 'https://example.com/reset?token=secret',
                    $session_id: 'session-1',
                    $exception_list: [
                        {
                            stacktrace: {
                                frames: [
                                    {
                                        source: 'src/checkout.ts',
                                        line: 42,
                                        resolved_name: 'parseDate',
                                        resolved: true,
                                        in_app: true,
                                    },
                                ],
                            },
                        },
                    ],
                },
            },
        })

        expect(response.error).toBeUndefined()
        const mutation = parseJSON((response.invocation.queueParameters as any).body).query
        expect(mutation).toContain('title: "RangeError: Invalid Date"')
        expect(mutation).not.toContain('token=secret')
        expect(mutation).toContain(
            'description: "```\\nInvalid Date\\n```\\n\\n- Session replay: https://us.posthog.com/projects/1/replay/session-1\\n\\n```\\n  File \\"checkout.ts\\", line: 42, in: parseDate\\n```"'
        )
    })

    it.each<[string, string | undefined, string | null]>([
        ['sends the chosen priority', '2', 'teamId: "linear-team-id" priority: 2 })'],
        ['sends the no priority choice as 0', '0', 'teamId: "linear-team-id" priority: 0 })'],
        ['sends no priority when the input is empty', undefined, null],
        ['sends no priority when the input is cleared', '', null],
        ['sends no priority when the value is not a number', 'high', null],
        ['sends no priority when the value is out of range', '7', null],
        ['sends no priority when the value is fractional', '4.9', null],
        ['sends no priority when the value has a numeric prefix', '4garbage', null],
    ])('%s', async (_name, priority, expectedMutationPart) => {
        const response = await tester.invoke({ ...baseInputs, priority })

        expect(response.error).toBeUndefined()
        const mutation = parseJSON((response.invocation.queueParameters as any).body).query
        if (expectedMutationPart) {
            expect(mutation).toContain(expectedMutationPart)
        } else {
            expect(mutation).toContain('teamId: "linear-team-id" })')
            expect(mutation).not.toContain('priority')
        }
    })

    it('surfaces non-2xx Linear API errors instead of stack underflow', async () => {
        const response = await tester.invoke(baseInputs, {
            event: {
                properties: {
                    $exception_list: [
                        {
                            stacktrace: {
                                frames: [
                                    {
                                        source: 'src/checkout.ts',
                                        line: 42,
                                        resolved_name: 'parseDate',
                                        resolved: true,
                                        in_app: true,
                                    },
                                ],
                            },
                        },
                    ],
                },
            },
        })
        expect(response.error).toBeUndefined()
        expect(response.finished).toBe(false)

        const fetchResponse = await tester.invokeFetchResponse(response.invocation, {
            status: 403,
            body: { errors: [{ message: 'Authentication required' }] },
        })
        expect(fetchResponse).toMatchObject({
            finished: true,
            error: "Failed to post create issue in Linear: 403: {'errors': [{'message': 'Authentication required'}]}",
        })
    })
})
