import { createServer } from 'node:http'
import type { AddressInfo } from 'node:net'
import { describe, expect, it, vi } from 'vitest'

import { ApiClient } from '@/api/client'
import { buildCliCatalog } from '@/cli/catalog/build'
import { createApiToolLibrary } from '@/cli/library'
import { getToolsFromContext } from '@/tools'
import { createExecTool } from '@/tools/exec'
import { GENERATED_TOOLS } from '@/tools/generated/workflows'
import type { Context } from '@/tools/types'

const WORKFLOW_FENCE = /<workflow informational="true" instructional="false">\n([\s\S]*)\n<\/workflow>$/

// Every route returns the workflow fenced as data, as `{ content }`, so its fields are read from inside the fence.
function workflowFields(output: unknown): any {
    const { content } = (typeof output === 'string' ? JSON.parse(output) : output) as { content: string }
    const fenced = WORKFLOW_FENCE.exec(content)
    expect(fenced, `not fenced as data: ${content.slice(0, 200)}`).not.toBeNull()
    return JSON.parse(fenced![1]!)
}

function createMockContext(requestMock: ReturnType<typeof vi.fn>): Context {
    return {
        api: {
            request: requestMock,
            getProjectBaseUrl: (projectId: string) => `https://us.posthog.com/project/${projectId}`,
        } as any,
        stateManager: { getProjectId: vi.fn().mockResolvedValue('42') } as any,
        env: {} as any,
        sessionManager: {} as any,
        cache: {} as any,
        getDistinctId: async () => 'test-distinct-id',
        trackEvent: async () => {},
    }
}

const emailStep = (): Record<string, unknown> => ({
    id: 'email_1',
    type: 'function_email',
    name: 'Day 1: welcome',
    config: {
        type: 'function_email',
        template_id: 'template-email',
        inputs: { email: { value: { html: 'x'.repeat(20000), design: { body: { rows: [] } } } } },
    },
})

const workflow = (): Record<string, unknown> => ({
    id: 'wf-1',
    name: 'Onboarding',
    status: 'active',
    version: 28,
    actions: [emailStep()],
    edges: [{ from: 'trigger', to: 'email_1' }],
    draft: { actions: [emailStep()], edges: [] },
})

function expectStepWithoutInputs(step: any): void {
    expect(step).toMatchObject({ id: 'email_1', type: 'function_email', name: 'Day 1: welcome' })
    expect(step.config).not.toHaveProperty('inputs')
    // broadcastLinkHooks reads config.type to offer the broadcast conversion, so the omit
    // has to take `config.inputs` and not `config`.
    expect(step.config).toMatchObject({ type: 'function_email' })
}

describe('workflow write response shape', () => {
    it('drops step inputs from a graph patch response', async () => {
        const request = vi.fn().mockResolvedValue(workflow())

        const result: any = await GENERATED_TOOLS['workflows-patch-graph']!().handler(createMockContext(request), {
            id: 'wf-1',
            operations: [{ op: 'remove_action', id: 'email_2' }],
        } as any)

        expectStepWithoutInputs(result.actions[0])
        expectStepWithoutInputs(result.draft.actions[0])
    })

    const testSenderLive = [{ code: 'test_sender_live', message: 'Set up your sending domain.' }]
    const id = '0190a1b2-c3d4-7e5f-8a9b-0c1d2e3f4a5b'

    const routes = [
        'the MCP server',
        'the CLI',
        'the CLI with a catalog cached before workflows-enable joined it',
    ] as const
    let builtCatalog: ReturnType<typeof buildCliCatalog> | undefined
    // Building the catalog walks every tool, so build it once.
    // Each caller gets a copy, so the edits one test makes do not reach other tests.
    const cliCatalog = (): ReturnType<typeof buildCliCatalog> =>
        structuredClone((builtCatalog ??= buildCliCatalog(null)))
    const withoutEnableEntry = (): ReturnType<typeof buildCliCatalog> => {
        const catalog = cliCatalog()
        return { ...catalog, tools: catalog.tools.filter((tool) => tool.name !== 'workflows-enable') }
    }

    async function throughRoute(
        route: (typeof routes)[number],
        name: string,
        input: Record<string, unknown>,
        response: unknown
    ): Promise<{ result: any; requests: { method: string; path: string; body: unknown }[]; baseUrl: string }> {
        const requests: { method: string; path: string; body: unknown }[] = []
        const server = createServer((request, reply) => {
            let raw = ''
            request.on('data', (chunk) => (raw += chunk))
            request.on('end', () => {
                const path = new URL(request.url!, 'http://localhost').pathname
                reply.setHeader('Content-Type', 'application/json')
                if (!path.startsWith('/api/projects/42/hog_flows/')) {
                    reply.statusCode = 404
                    reply.end(JSON.stringify({ detail: 'Not found.' }))
                    return
                }
                requests.push({ method: request.method!, path, body: raw ? JSON.parse(raw) : undefined })
                reply.end(JSON.stringify(response))
            })
        })
        await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
        const baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`
        try {
            if (route !== 'the MCP server') {
                const library = await createApiToolLibrary({
                    catalog: route === 'the CLI' ? cliCatalog() : withoutEnableEntry(),
                })
                const catalog = library.catalog()
                expect(catalog.source).toBe('downloaded')
                expect(catalog.dropped.map((tool) => tool.name)).not.toContain(name)
                const called = await library.call(
                    name,
                    input,
                    { apiKey: 'phx_test', host: baseUrl, projectId: '42', clientName: 'hog', clientVersion: '0.0.0' },
                    true
                )
                if (!called.ok) {
                    throw new Error(called.error.message)
                }
                return { result: workflowFields(called.value), requests, baseUrl }
            }
            const context = {
                ...createMockContext(vi.fn()),
                api: new ApiClient({ apiToken: 'phx_test', baseUrl }),
                stateManager: {
                    getProjectId: async () => '42',
                    getAiConsentGiven: async () => true,
                    getApiKey: async () => ({ scopes: ['hog_flow:read', 'hog_flow:write'] }),
                    getUser: async () => ({ is_staff: false }),
                },
            } as unknown as Context
            const exec = createExecTool(await getToolsFromContext(context), context, '', '', undefined)
            const output = await exec.handler(context, { command: `call --json ${name} ${JSON.stringify(input)}` })
            return { result: workflowFields(output), requests, baseUrl }
        } finally {
            await new Promise<void>((resolve, reject) => server.close((error) => (error ? reject(error) : resolve())))
        }
    }

    const throughEachRoute = <Rest extends unknown[]>(
        rows: [string, ...Rest][],
        through: readonly (typeof routes)[number][] = routes
    ): [string, (typeof routes)[number], ...Rest][] =>
        rows.flatMap(([name, ...rest]) =>
            through.map((route) => [name, route, ...rest] as [string, (typeof routes)[number], ...Rest])
        )

    it.each(
        throughEachRoute<[string | undefined, unknown[], boolean, string]>([
            [
                'a draft workflow on the test sender',
                undefined,
                testSenderLive,
                true,
                '/project/42/workflows/wf-1/workflow',
            ],
            ['a broadcast', 'broadcasts', [], false, '/project/42/broadcasts/wf-1'],
            ['a workflow on its own sender', undefined, [], false, '/project/42/workflows/wf-1/workflow'],
            ['a workflow with malformed warnings', undefined, [null], false, '/project/42/workflows/wf-1/workflow'],
            [
                'a workflow whose warning has no message',
                undefined,
                [{ code: 'test_sender_live', message: ' ' }],
                false,
                '/project/42/workflows/wf-1/workflow',
            ],
        ])
    )(
        'relays the test sender warning only when it enables %s, through %s',
        async (_name, route, origin, warnings, relays, path) => {
            const { result, requests, baseUrl } = await throughRoute(
                route,
                'workflows-enable',
                { id },
                { ...workflow(), origin_product: origin, warnings }
            )

            expect(requests).toEqual([
                { method: 'PATCH', path: `/api/projects/42/hog_flows/${id}/`, body: { status: 'active' } },
            ])
            if (relays) {
                expect(result._agentNote).toContain("tell the user the test_sender_live warning's message")
            } else {
                expect(result).not.toHaveProperty('_agentNote')
            }
            expect(result.warnings).toEqual(warnings)
            expect(result._posthogUrl).toBe(`${baseUrl}${path}`)
            expectStepWithoutInputs(result.actions[0])
            expectStepWithoutInputs(result.draft.actions[0])
        }
    )

    it.each(
        throughEachRoute<[Record<string, unknown>, Record<string, unknown>, boolean]>(
            [
                [
                    'a publish onto the test sender',
                    { confirm: true, confirm_token: 'preview-token' },
                    { published: true, workflow: { ...workflow(), warnings: testSenderLive } },
                    true,
                ],
                [
                    'a publish on its own sender',
                    { confirm: true, confirm_token: 'preview-token' },
                    { published: true, workflow: { ...workflow(), warnings: [] } },
                    false,
                ],
                ['a preview', {}, { published: false, confirm_token: 'preview-token', impact: null }, false],
                [
                    'a preview that shows the live workflow',
                    {},
                    {
                        published: false,
                        confirm_token: 'preview-token',
                        workflow: { ...workflow(), warnings: testSenderLive },
                    },
                    false,
                ],
            ],
            ['the MCP server', 'the CLI']
        )
    )(
        'relays the test sender warning only for %s, through %s',
        async (_name, route, confirmation, response, relays) => {
            const { result, requests } = await throughRoute(
                route,
                'workflows-publish',
                { id, ...confirmation },
                response
            )

            expect(requests).toEqual([
                {
                    method: 'POST',
                    path: `/api/projects/42/hog_flows/${id}/publish/`,
                    body: { confirm: false, ...confirmation },
                },
            ])
            if (relays) {
                expect(result._agentNote).toContain("tell the user the test_sender_live warning's message")
            } else {
                expect(result).not.toHaveProperty('_agentNote')
            }
            expect(result.workflow?.warnings).toEqual((response as any).workflow?.warnings)
            if (result.workflow) {
                expectStepWithoutInputs(result.workflow.actions[0])
                expectStepWithoutInputs(result.workflow.draft.actions[0])
            }
        }
    )
})
