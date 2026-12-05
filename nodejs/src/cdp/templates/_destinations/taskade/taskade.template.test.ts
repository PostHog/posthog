import { DateTime } from 'luxon'

import { parseJSON } from '~/common/utils/json-parse'

import { TemplateTester } from '../../test/test-helpers'
import { template } from './taskade.template'

describe('taskade template', () => {
    const tester = new TemplateTester(template)

    const inputs = {
        access_token: 'test-access-token',
        project_id: 'test-project-id',
    }

    beforeEach(async () => {
        await tester.beforeEach()
        const fixedTime = DateTime.fromISO('2025-01-01T00:00:00Z').toJSDate()
        jest.spyOn(Date, 'now').mockReturnValue(fixedTime.getTime())
    })

    it('should create a task with the default text', async () => {
        const response = await tester.invoke(inputs, {
            event: { event: 'survey sent' },
            person: { name: 'max@example.com' },
        })

        expect(response.error).toBeUndefined()
        expect(response.finished).toEqual(false)
        expect(response.invocation.queueParameters).toMatchInlineSnapshot(`
            {
              "body": "{"projectId":"test-project-id","tasks":[{"contentType":"text/markdown","content":"max@example.com triggered survey sent ([view in PostHog](https://us.posthog.com/projects/1/events/1234))","placement":"beforeend"}]}",
              "headers": {
                "Authorization": "Bearer test-access-token",
                "Content-Type": "application/json",
              },
              "method": "POST",
              "type": "fetch",
              "url": "https://www.taskade.com/api/v2/createTask",
            }
        `)

        const fetchResponse = await tester.invokeFetchResponse(response.invocation, {
            status: 200,
            body: { ok: true, items: [{ id: 'task-id' }] },
        })

        expect(fetchResponse.finished).toBe(true)
        expect(fetchResponse.error).toBeUndefined()
    })

    it('should cut the task text to 2000 characters', async () => {
        const response = await tester.invoke({ ...inputs, content: 'a'.repeat(2500) })

        const body = parseJSON((response.invocation.queueParameters as any).body)
        expect(body.tasks[0].content).toEqual('a'.repeat(2000))
    })

    it('should send text with line breaks as one task', async () => {
        const response = await tester.invoke({ ...inputs, content: 'first line\n\nsecond line' })

        const body = parseJSON((response.invocation.queueParameters as any).body)
        expect(body.tasks).toHaveLength(1)
        expect(body.tasks[0].content).toEqual('first line  second line')
    })

    it('should not send a request if the task text is empty', async () => {
        const response = await tester.invoke({ ...inputs, content: ' \n ' })

        expect(response.error).toBeUndefined()
        expect(response.finished).toBe(true)
        expect(response.invocation.queueParameters).toBeFalsy()
        expect(response.logs.some((log) => log.message.includes('The task text is empty. Skipping.'))).toBe(true)
    })

    it('should throw an error if the request fails', async () => {
        let response = await tester.invoke(inputs)

        response = await tester.invokeFetchResponse(response.invocation, {
            status: 404,
            body: { ok: false, code: 'NOT_FOUND', message: 'Document not found' },
        })

        expect(response.error).toMatchInlineSnapshot(
            `"Error from taskade.com (status 404): {'ok': false, 'code': 'NOT_FOUND', 'message': 'Document not found'}"`
        )
    })
})
