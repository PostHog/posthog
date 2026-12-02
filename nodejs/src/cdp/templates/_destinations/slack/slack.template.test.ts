import { parseJSON } from '~/common/utils/json-parse'

import { TemplateTester } from '../../test/test-helpers'
import { template } from './slack.template'

describe('slack template', () => {
    const tester = new TemplateTester(template)

    const commonInputs = {
        slack_workspace: { $integration_id: 1, $credential: 'slack_workspace' },
        icon_emoji: ':hedgehog:',
        username: 'PostHog',
        channel: 'channel',
        blocks: [],
        text: 'hello',
    }

    // What the thread_ts input's description tells people to paste.
    const THREAD_TS_EXPRESSION = '{event.properties.thread_ts ?? event.properties.ts}'

    const slackMessage = (properties: Record<string, any> = {}): any => ({
        event: {
            event: '$slack_message_received',
            properties: { channel: 'C0ALERTS', ts: '1700000000.000100', thread_ts: null, ...properties },
        },
    })

    const bodyOf = (queueParameters: any): any => parseJSON(queueParameters.body)

    beforeEach(async () => {
        await tester.beforeEach()
    })

    it.each([
        [
            'post a new message',
            {},
            'https://slack.com/api/chat.postMessage',
            { channel: 'channel', icon_emoji: ':hedgehog:', username: 'PostHog', blocks: [], text: 'hello' },
        ],
        [
            // Slack refuses chat.update calls that carry thread_ts, and the edited message keeps its bot name
            // and icon, so none of the three may be sent.
            'edit the message given by update_ts',
            { update_ts: '1700000000.000200', thread_ts: '1699999999.000000', attachments: [] },
            'https://slack.com/api/chat.update',
            // chat.update keeps the old attachments unless the request sends an empty list.
            { channel: 'channel', ts: '1700000000.000200', blocks: [], text: 'hello', attachments: [] },
        ],
    ])('should %s', async (_name, inputs, expectedUrl, expectedBody) => {
        const response = await tester.invoke({ ...commonInputs, ...inputs })

        expect(response.error).toBeUndefined()
        expect(response.invocation.queueParameters).toMatchObject({
            url: expectedUrl,
            method: 'POST',
            auth_input: 'slack_workspace',
            headers: { 'Content-Type': 'application/json' },
        })
        expect(bodyOf(response.invocation.queueParameters)).toEqual(expectedBody)

        const fetchResponse = await tester.invokeFetchResponse(response.invocation, {
            status: 200,
            body: { ok: true, channel: 'C0123ABC', ts: '1700000000.000200', message: { text: 'hello' } },
        })
        expect(fetchResponse.finished).toBe(true)
        expect(fetchResponse.error).toBeUndefined()
        // A later workflow step reads the ts to reply in the thread of this message.
        expect(fetchResponse.execResult).toEqual({ channel: 'C0123ABC', ts: '1700000000.000200' })
    })

    it('preserves separate metadata and chart attachments', async () => {
        const attachments = [
            { color: '#D97706', blocks: [{ type: 'section', text: { type: 'plain_text', text: 'Limit crossed' } }] },
            { blocks: [{ type: 'image', image_url: 'https://example.com/chart.png', alt_text: 'Insight chart' }] },
        ]
        const response = await tester.invoke({ ...commonInputs, text: '', attachments })

        expect(response.error).toBeUndefined()
        expect(bodyOf(response.invocation.queueParameters)).toMatchObject({ attachments, text: '', blocks: [] })
    })

    it.each([
        ['a top-level post, reply under that post', {}, '1700000000.000100'],
        ['a thread reply, reply in the same thread', { thread_ts: '1699999999.000000' }, '1699999999.000000'],
    ])('given %s', async (_name, properties, expected) => {
        const response = await tester.invoke(
            { ...commonInputs, thread_ts: THREAD_TS_EXPRESSION },
            slackMessage(properties)
        )

        expect(response.error).toBeUndefined()
        expect(bodyOf(response.invocation.queueParameters).thread_ts).toEqual(expected)
    })

    it.each([
        ['the input is unset', undefined],
        ['the input is empty', ''],
        // An event with no Slack timestamps resolves the expression to null, which must not be sent
        // either: Slack answers invalid_arguments instead of posting to the channel.
        ['the expression resolves to nothing', THREAD_TS_EXPRESSION],
    ])('should omit thread_ts when %s', async (_name, thread_ts) => {
        const response = await tester.invoke({ ...commonInputs, thread_ts })

        expect(response.error).toBeUndefined()
        expect(bodyOf(response.invocation.queueParameters)).not.toHaveProperty('thread_ts')
    })

    // Both fields carry a default, so a connection without chat:write.customize would send them and
    // have Slack refuse the whole message. The granted scopes decide, not the saved value.
    it.each([
        ['the scope is granted', 'chat:write,chat:write.customize', true],
        ['the scope list has spaces', 'chat:write, chat:write.customize', true],
        // An install predating the recorded scope list keeps its customization, the same fail-open
        // the config UI applies.
        ['no scopes are recorded', '', true],
        ['the scope is absent', 'channels:read,groups:read,chat:write', false],
        // A prefix match on the granted list would wrongly accept this one.
        ['only the chat:write prefix is granted', 'chat:write', false],
    ])('given %s, sends the appearance fields: %s', async (_name, scope, expected) => {
        const response = await tester.invoke({
            ...commonInputs,
            slack_workspace: { $integration_id: 1, $credential: 'slack_workspace', scope },
        })

        expect(response.error).toBeUndefined()
        const body = bodyOf(response.invocation.queueParameters)
        expect(['icon_emoji' in body, 'username' in body]).toEqual([expected, expected])
    })

    // Clearing these has to keep the request inside chat:write, so a workspace that never granted
    // chat:write.customize has a way to make the destination work. The UI writes '' on clear, but an
    // API caller can leave the input unset or null, and neither may reach Slack either.
    it.each([
        ['icon_emoji', 'cleared in the UI', ''],
        ['icon_emoji', 'unset', undefined],
        ['icon_emoji', 'null', null],
        ['username', 'cleared in the UI', ''],
        ['username', 'unset', undefined],
        ['username', 'null', null],
    ])('should omit %s when it is %s', async (key, _name, value) => {
        const response = await tester.invoke({ ...commonInputs, [key]: value })

        expect(response.error).toBeUndefined()
        expect(bodyOf(response.invocation.queueParameters)).not.toHaveProperty(key)
    })

    it.each([
        ['a non-200 status', { status: 400, body: { ok: true } }, "Failed to post message to Slack: 400: {'ok': true}"],
        ['ok: false', { status: 200, body: { ok: false } }, "Failed to post message to Slack: 200: {'ok': false}"],
        [
            'an edit Slack refuses',
            { status: 200, body: { ok: false, error: 'cant_update_message' } },
            "Failed to update message to Slack: 200: {'ok': false, 'error': 'cant_update_message'}",
            { update_ts: '1700000000.000200' },
        ],
    ])('should throw on %s', async (_name, fetchResponse, expectedError, inputs: Record<string, any> = {}) => {
        let response = await tester.invoke({ ...commonInputs, ...inputs })
        response = await tester.invokeFetchResponse(response.invocation, fetchResponse)

        expect(response.error).toEqual(expectedError)
    })
})
