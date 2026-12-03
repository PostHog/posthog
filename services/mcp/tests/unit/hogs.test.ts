import { describe, expect, it, vi } from 'vitest'

import { hogsToolsToExclude } from '@/hono/request-state-resolver'
import { GENERATED_TOOLS } from '@/tools/generated/hogs'
import type { Context } from '@/tools/types'

describe('Hogs session tools', () => {
    const reads = ['hogs:read', 'hogs_scout:read']
    const writes = [...reads, 'hogs_scout:write', 'hogs_task:write']
    it('limits discovery to the task that holds a server-issued Hogs credential', () => {
        for (const excluded of [
            hogsToolsToExclude(undefined, undefined, writes),
            hogsToolsToExclude('other-task', 'task-1', writes),
            hogsToolsToExclude('task-1', 'task-1', ['hogs:read', 'hogs:write']),
        ]) {
            expect(excluded).toEqual(
                expect.arrayContaining(['hogs-topic-get', 'hogs-scout-create', 'hogs-scout-set-enabled'])
            )
        }
        expect(hogsToolsToExclude('task-1', 'task-1', reads)).toEqual(
            expect.arrayContaining([
                'hogs-scout-create',
                'hogs-scout-set-enabled',
                'hogs-task-start',
                'hogs-task-wait',
                'hogs-task-answer',
            ])
        )
        expect(hogsToolsToExclude('task-1', 'task-1', [...reads, 'hogs_scout:write'])).toEqual(
            expect.arrayContaining(['hogs-task-start', 'hogs-task-wait', 'hogs-task-answer'])
        )
        expect(hogsToolsToExclude('task-1', 'task-1', writes)).toEqual([])
    })

    it('uses the authenticated project and routes both operations through the bound topic', async () => {
        const request = vi.fn().mockResolvedValue({})
        const context = { api: { request }, stateManager: { getProjectId: async () => '42' } } as unknown as Context
        const topic = 'ea8042a5-16cc-46e7-88a1-4ac678ac947c'
        const scout = '7fd113d5-aefe-4dbf-a4ae-505c1138a6b8'
        const body = { name: 'Activation', instructions: 'Report material changes to activation.' }
        const create = GENERATED_TOOLS['hogs-scout-create']!()
        const toggle = GENERATED_TOOLS['hogs-scout-set-enabled']!()
        await create.handler(context, create.schema.parse({ id: topic, ...body }))
        await toggle.handler(context, toggle.schema.parse({ id: topic, scout_id: scout, enabled: false }))
        expect(request.mock.calls).toEqual([
            [{ method: 'POST', path: `/api/projects/42/hogs/topics/${topic}/scouts/`, body }],
            [
                {
                    method: 'POST',
                    path: `/api/projects/42/hogs/topics/${topic}/scout_status/`,
                    body: { scout_id: scout, enabled: false },
                },
            ],
        ])
    })

    it('routes task operations through the bound topic', async () => {
        const request = vi.fn().mockResolvedValue({})
        const context = { api: { request }, stateManager: { getProjectId: async () => '42' } } as unknown as Context
        const id = 'ea8042a5-16cc-46e7-88a1-4ac678ac947c'
        const request_id = '7fd113d5-aefe-4dbf-a4ae-505c1138a6b8'
        const item_id = 'a47f3d2b-5c29-45b7-b2cf-1c371037a1db'
        const question_run_id = '114da288-65bd-47bd-9e96-1f12465473e6'
        const start = GENERATED_TOOLS['hogs-task-start']!()
        const wait = GENERATED_TOOLS['hogs-task-wait']!()
        const answer = GENERATED_TOOLS['hogs-task-answer']!()
        await start.handler(
            context,
            start.schema.parse({ id, request_id, title: 'Investigate', brief: 'Find the cause.' })
        )
        await wait.handler(context, wait.schema.parse({ id, request_id, item_ids: [item_id] }))
        await answer.handler(context, answer.schema.parse({ id, request_id, item_id, question_run_id, answer: 'Yes.' }))
        expect(request.mock.calls).toEqual([
            [
                {
                    method: 'POST',
                    path: `/api/projects/42/hogs/topics/${id}/tasks/start/`,
                    body: { request_id, title: 'Investigate', brief: 'Find the cause.' },
                },
            ],
            [
                {
                    method: 'POST',
                    path: `/api/projects/42/hogs/topics/${id}/tasks/wait/`,
                    body: { request_id, item_ids: [item_id] },
                },
            ],
            [
                {
                    method: 'POST',
                    path: `/api/projects/42/hogs/topics/${id}/tasks/answer/`,
                    body: { request_id, item_id, question_run_id, answer: 'Yes.' },
                },
            ],
        ])
    })
})
