import { AddressInfo, Server, Socket, createServer } from 'node:net'
import pino from 'pino'

import { ENDPOINT_THAT_REFUSES_CONNECTIONS } from '~/cdp/_tests/email-delivery-fakes'
import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'

import { SesTransport } from '../ses-transport'
import {
    FakeSesEndpoint,
    SES_ACCESS_DENIED,
    SES_REJECTED,
    SES_SENDING_RATE,
    SES_SERVER_ERROR,
    SES_THROTTLE,
    SesReply,
} from './_tests/fake-ses-endpoint'
import { SES_SEND_TIMEOUT_MS } from './sandbox-deadlines'
import { SandboxMessage } from './sandbox-message'
import { SandboxSesClient } from './sandbox-ses-client'

const EVENT_LOOP_TURNS_FOR_A_LOCAL_REQUEST = 10_000

const untilTrueBefore = async (condition: () => boolean, send: Promise<unknown>): Promise<void> => {
    let settled = false
    void send.then(
        () => (settled = true),
        () => (settled = true)
    )
    for (let turn = 0; !condition(); turn++) {
        if (settled || turn === EVENT_LOOP_TURNS_FOR_A_LOCAL_REQUEST) {
            throw new Error('The endpoint never saw the send')
        }
        await new Promise((resolve) => setImmediate(resolve))
    }
}

const captureLogRecords = (): { records: Record<string, unknown>[]; stop: () => void } => {
    const target = logger as unknown as { pino: pino.Logger }
    const original = target.pino
    const records: Record<string, unknown>[] = []
    target.pino = pino({ level: 'warn' }, { write: (line: string) => void records.push(parseJSON(line)) })
    return { records, stop: () => void (target.pino = original) }
}

describe('SandboxSesClient', () => {
    const message: SandboxMessage = {
        from: { address: 'sandbox@send.example.com', name: 'Acme "Labs" via PostHog' },
        to: { address: 'Member@Example.com' },
        subject: 'Hi',
        text: 'Hello',
        html: '<p>Hello</p>',
        headers: [{ name: 'X-PostHog-Organization-Id', value: 'org-1' }],
    }
    const tags = {
        teamId: 2,
        hogFlowId: '0190f0f0-0000-7000-8000-000000000001',
        invocationId: '0190f0f0-0000-7000-8000-000000000002',
        actionId: 'action_email_sandbox_1',
        flowVersion: 4,
        isTest: false,
    }
    const runTags = {
        ph_sbx_team: '2',
        ph_sbx_flow: tags.hogFlowId,
        ph_sbx_run: tags.invocationId,
        ph_sbx_action: 'action_email_sandbox_1',
        ph_sbx_version: '4',
        ph_sbx_test: 'false',
    }
    const parentRunId = '0190f0f0-0000-7000-8000-000000000003'

    const settings = { configurationSet: 'sandbox-config-set', tenantName: 'sandbox-tenant' }

    let ses: FakeSesEndpoint
    let transport: SesTransport
    let client: SandboxSesClient

    beforeEach(async () => {
        ses = new FakeSesEndpoint()
        const endpoint = await ses.start()
        transport = new SesTransport({ region: 'us-east-1', endpoint })
        client = new SandboxSesClient(transport, settings)
    })

    afterEach(async () => {
        transport.destroy()
        await ses.stop()
    })

    it.each([
        ['a workflow run', tags, runTags],
        [
            'a batch-triggered run, with its parent run',
            { ...tags, parentRunId },
            { ...runTags, ph_sbx_parent_run: parentRunId },
        ],
    ])(
        'delivers one message to one To address through the sandbox configuration set and tenant, tagged with %s',
        async (_name, sendTags, emailTags) => {
            await expect(client.send(message, sendTags)).resolves.toEqual({ status: 'accepted', messageId: 'ses-1' })

            expect(ses.delivered).toEqual([
                {
                    messageId: 'ses-1',
                    from: { name: 'Acme "Labs" via PostHog', address: 'sandbox@send.example.com' },
                    to: [{ name: '', address: 'Member@Example.com' }],
                    cc: [],
                    bcc: [],
                    replyTo: [],
                    subject: 'Hi',
                    text: 'Hello',
                    html: '<p>Hello</p>',
                    headers: { 'X-PostHog-Organization-Id': 'org-1' },
                    tags: emailTags,
                    tenantName: 'sandbox-tenant',
                    configurationSet: 'sandbox-config-set',
                },
            ])
        }
    )

    it('delivers a sender and recipient name outside ASCII intact', async () => {
        await client.send(
            {
                ...message,
                from: { ...message.from, name: 'Zürich Café via PostHog' },
                to: { address: 'member@example.com', name: 'Ōta Jun' },
            },
            tags
        )

        expect(ses.delivered.map(({ from, to }) => ({ from, to }))).toEqual([
            {
                from: { name: 'Zürich Café via PostHog', address: 'sandbox@send.example.com' },
                to: [{ name: 'Ōta Jun', address: 'member@example.com' }],
            },
        ])
    })

    const MAY_HAVE_SENT = { status: 'failed', reason: 'ses_outcome_unknown' }

    it.each<[string, SesReply, object, number]>([
        ['a throttle', SES_THROTTLE, { status: 'retry', reason: 'ses_throttled' }, 0],
        ['a sending-rate limit', SES_SENDING_RATE, { status: 'retry', reason: 'ses_throttled' }, 0],
        ['a rejected message', SES_REJECTED, { status: 'failed', reason: 'ses_rejected' }, 0],
        ['a server error', SES_SERVER_ERROR, MAY_HAVE_SENT, 0],
        ['a dropped connection', { kind: 'drop' }, MAY_HAVE_SENT, 0],
        ['an answer without a message id', { kind: 'accept-without-id' }, MAY_HAVE_SENT, 0],
        ['a connection reset after SES took the email', { kind: 'deliver-then-reset' }, MAY_HAVE_SENT, 1],
    ])('reports %s after one attempt', async (_name, reply, expected, delivered) => {
        ses.replyAlways(reply)

        await expect(client.send(message, tags)).resolves.toEqual(expected)
        expect(ses.attempts).toBe(1)
        expect(ses.delivered).toHaveLength(delivered)
    })

    it('retries a send whose connection to SES never opened', async () => {
        const unreachable = new SesTransport({ region: 'us-east-1', endpoint: ENDPOINT_THAT_REFUSES_CONNECTIONS })
        try {
            await expect(new SandboxSesClient(unreachable, settings).send(message, tags)).resolves.toEqual({
                status: 'retry',
                reason: 'ses_transient',
            })
        } finally {
            unreachable.destroy()
        }
    })

    it('retries a send whose deadline passes before its TLS handshake with SES completes', async () => {
        const sockets: Socket[] = []
        const silentServer: Server = createServer((socket) => void sockets.push(socket))
        await new Promise<void>((resolve) => silentServer.listen(0, '127.0.0.1', resolve))
        const { port } = silentServer.address() as AddressInfo
        const stalled = new SesTransport({ region: 'us-east-1', endpoint: `https://127.0.0.1:${port}` })
        jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
        try {
            const result = new SandboxSesClient(stalled, settings).send(message, tags)
            await untilTrueBefore(() => sockets.length === 1, result)
            await jest.advanceTimersByTimeAsync(SES_SEND_TIMEOUT_MS)

            await expect(result).resolves.toEqual({ status: 'retry', reason: 'ses_transient' })
        } finally {
            jest.useRealTimers()
            stalled.destroy()
            sockets.forEach((socket) => socket.destroy())
            await new Promise((resolve) => silentServer.close(resolve))
        }
    })

    const REJECTED = { status: 'failed', reason: 'ses_rejected' }

    it.each<[string, SesReply, string, object]>([
        [
            'an access denial, with the refused role and resource',
            SES_ACCESS_DENIED,
            SES_ACCESS_DENIED.message,
            REJECTED,
        ],
        [
            'a rejection that names recipients, without their addresses',
            {
                kind: 'error',
                status: 400,
                errorType: 'MessageRejected',
                message:
                    'Email address is not verified. The following identities failed the check: Member@Example.com, <ota.jun+test@example.com>',
            },
            'Email address is not verified. The following identities failed the check: <email> <email>',
            REJECTED,
        ],
        [
            'an answer without a message id',
            { kind: 'accept-without-id' },
            'No messageId returned from SES',
            MAY_HAVE_SENT,
        ],
    ])('logs the reason SES gives for %s', async (_name, reply, loggedReason, expected) => {
        ses.replyAlways(reply)
        const logs = captureLogRecords()
        try {
            await expect(client.send(message, tags)).resolves.toEqual(expected)
        } finally {
            logs.stop()
        }

        expect(logs.records).toEqual([
            expect.objectContaining({
                msg: expect.stringContaining('Sandbox SES send failed'),
                message: loggedReason,
                requestId: 'fake-request-id',
            }),
        ])
    })

    it('gives up on a send SES never answers without sending it again', async () => {
        ses.replyAlways({ kind: 'hang' })
        jest.useFakeTimers({ doNotFake: ['nextTick', 'setImmediate', 'queueMicrotask'] })
        try {
            const result = client.send(message, tags)
            await untilTrueBefore(() => ses.attempts === 1, result)
            await jest.advanceTimersByTimeAsync(SES_SEND_TIMEOUT_MS)

            await expect(result).resolves.toEqual(MAY_HAVE_SENT)
            expect(ses.attempts).toBe(1)
        } finally {
            jest.useRealTimers()
        }
    })
})
