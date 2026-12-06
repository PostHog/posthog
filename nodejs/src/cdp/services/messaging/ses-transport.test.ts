import { LookupAnswer, lookupAnswers, loopbackAddresses } from '~/tests/helpers/mocks/dns.mock'

import { ClientRequest, IncomingMessage, RequestListener, ServerResponse, createServer } from 'node:http'
import { createServer as createTlsServer } from 'node:https'
import { AddressInfo, Server, Socket, createServer as createTcpServer } from 'node:net'
import tls from 'node:tls'
import { register } from 'prom-client'

import { ENDPOINT_THAT_REFUSES_CONNECTIONS, attachmentFile, sesTransportFor } from '~/cdp/_tests/email-delivery-fakes'

import { SesClientOptions, SesSendOutcome, SesTransport } from './ses-transport'

const SDK_SOCKETS_PER_HOST = 50
const SENDS_QUEUED_FOR_A_SOCKET_GIVE_UP_MS = 10_000
const WITHOUT_A_CONNECTION_TIMEOUT_THE_SEND_HANGS_MS = 10_000

const LOOPBACK_ONLY_TEST_KEY = `-----BEGIN PRIVATE KEY-----
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQg42UWsxxJds3SJDeC
AMRVtNlqcPSxMOchAOwgC897cSehRANCAASvBCS7ojKBc0PRjxZEpA16wbZ45nP4
3tS4NtsPUVlajkZ84lHSGIQFzg5z72Eok/L5JyKeUf52eQ5umCTS/PKe
-----END PRIVATE KEY-----`

const LOOPBACK_ONLY_TEST_CERT = `-----BEGIN CERTIFICATE-----
MIIBjzCCATagAwIBAgIUYB/tygavSvNw1GXsN7EIl/nctyYwCgYIKoZIzj0EAwIw
FDESMBAGA1UEAwwJMTI3LjAuMC4xMCAXDTI2MTEyNjE2NTI1N1oYDzIxMjYxMTAy
MTY1MjU3WjAUMRIwEAYDVQQDDAkxMjcuMC4wLjEwWTATBgcqhkjOPQIBBggqhkjO
PQMBBwNCAASvBCS7ojKBc0PRjxZEpA16wbZ45nP43tS4NtsPUVlajkZ84lHSGIQF
zg5z72Eok/L5JyKeUf52eQ5umCTS/PKeo2QwYjAdBgNVHQ4EFgQU8JgOY9YzavZD
FgNhclc3Wbdzpd0wHwYDVR0jBBgwFoAU8JgOY9YzavZDFgNhclc3Wbdzpd0wDwYD
VR0TAQH/BAUwAwEB/zAPBgNVHREECDAGhwR/AAABMAoGCCqGSM49BAMCA0cAMEQC
IE7tbd9QvrxwRqXkvGBtmzZQZEAkBCwM3Tx1CgVLU9/DAiBQX6RNJlE7MnGYdv/c
qBUv5b+0DMLCHJZPCbZrNpcwuQ==
-----END CERTIFICATE-----`

const peerFor = {
    http: (listener: RequestListener): Server => createServer(listener),
    https: (listener: RequestListener): Server =>
        createTlsServer({ key: LOOPBACK_ONLY_TEST_KEY, cert: LOOPBACK_ONLY_TEST_CERT }, listener),
}

const trustTheTestCert = (): void => {
    const connect = tls.connect.bind(tls) as (options: tls.ConnectionOptions) => tls.TLSSocket
    jest.spyOn(tls, 'connect').mockImplementation(((options: tls.ConnectionOptions) =>
        connect({ ...options, ca: LOOPBACK_ONLY_TEST_CERT })) as typeof tls.connect)
}

const answerAccepted = (response: ServerResponse, messageId: string): void => {
    response.writeHead(200, { 'content-type': 'application/json' }).end(`{"MessageId":"${messageId}"}`)
}

const email = {
    FromEmailAddress: 'sender@example.com',
    Destination: { ToAddresses: ['recipient@example.com'] },
    Content: { Simple: { Subject: { Data: 'Report' }, Body: { Text: { Data: 'Attached.' } } } },
}
const { metadata, bytes } = attachmentFile({ filename: 'report.pdf', contentType: 'application/pdf' })
const files = [{ file: metadata, bytes }]
const withFiles = { email, files, deadline: new AbortController().signal }

async function metricValue(name: string, labels: Record<string, string>, metricName = name): Promise<number> {
    const metric = await register.getSingleMetric(name)!.get()
    const values: { labels: Partial<Record<string, string | number>>; value: number; metricName?: string }[] =
        metric.values
    const sample = values.find(
        (value) =>
            (value.metricName ?? name) === metricName &&
            Object.entries(labels).every(([key, labelValue]) => value.labels[key] === labelValue)
    )
    return sample?.value ?? 0
}

type RetryToken = { getRetryCount: () => number; getRetryDelay: () => number }

const retryToken = (retryCount: number): RetryToken => ({ getRetryCount: () => retryCount, getRetryDelay: () => 0 })

const retriesTwice = {
    acquireInitialRetryToken: (): Promise<RetryToken> => Promise.resolve(retryToken(0)),
    refreshRetryTokenForRetry: (token: RetryToken): Promise<RetryToken> =>
        token.getRetryCount() < 2
            ? Promise.resolve(retryToken(token.getRetryCount() + 1))
            : Promise.reject(new Error('no retries left')),
    recordSuccess: () => {},
}

const notFound: LookupAnswer = (_options, callback) =>
    callback(
        Object.assign(new Error('getaddrinfo ENOTFOUND ses.invalid'), {
            code: 'ENOTFOUND',
            syscall: 'getaddrinfo',
            hostname: 'ses.invalid',
        })
    )

describe('SesTransport', () => {
    let transport: SesTransport | undefined
    let peer: Server | undefined
    const peerSockets = new Set<Socket>()

    const listen = async (server: Server): Promise<number> => {
        peer = server
        server.on('connection', (socket: Socket) => {
            peerSockets.add(socket)
            socket.on('close', () => peerSockets.delete(socket))
        })
        await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve))
        return (server.address() as AddressInfo).port
    }

    afterEach(async () => {
        transport?.destroy()
        transport = undefined
        peerSockets.forEach((socket) => socket.destroy())
        await new Promise<void>((resolve) => (peer ? peer.close(() => resolve()) : resolve()))
        peer = undefined
        jest.restoreAllMocks()
    })

    const sesPeer = async (
        protocol: keyof typeof peerFor,
        onRequest: (request: IncomingMessage, response: ServerResponse) => void
    ): Promise<{ endpoint: string; connections: Set<Socket> }> => {
        if (protocol === 'https') {
            trustTheTestCert()
        }
        const connections = new Set<Socket>()
        const port = await listen(
            peerFor[protocol]((request, response) => {
                connections.add(request.socket)
                request.resume()
                request.on('end', () => onRequest(request, response))
            })
        )
        return { endpoint: `${protocol}://127.0.0.1:${port}`, connections }
    }

    const sends = {
        'an email': () => ({ email, mode: 'one_attempt' as const }),
        'an email with files': () => withFiles,
    }
    const sendKinds = Object.keys(sends) as (keyof typeof sends)[]
    const eachProtocolAndSend = (['http', 'https'] as const).flatMap((protocol) =>
        sendKinds.map((kind) => [protocol, kind] as const)
    )

    const outcomeName = (outcome: SesSendOutcome): string =>
        outcome.kind === 'not_sent' ? `not_sent:${outcome.reason}` : outcome.kind

    it.each(eachProtocolAndSend)(
        'over %s, opens a connection for each of %s in flight, also past the sockets the SDK keeps per host',
        async (protocol, kind) => {
            const inFlight = SDK_SOCKETS_PER_HOST + 1
            const held: ServerResponse[] = []
            let heldAtOnce = 0
            const ses = await sesPeer(protocol, (_request, response) => {
                held.push(response)
                heldAtOnce = Math.max(heldAtOnce, held.length)
                if (held.length === inFlight) {
                    held.forEach((answer, index) => answerAccepted(answer, `m-${index}`))
                }
            })
            transport = sesTransportFor({ endpoint: ses.endpoint })

            const outcomes = await Promise.all(Array.from({ length: inFlight }, () => transport!.send(sends[kind]())))

            expect({
                heldAtOnce,
                accepted: outcomes.filter(({ kind }) => kind === 'accepted').length,
                connections: ses.connections.size,
            }).toEqual({ heldAtOnce: inFlight, accepted: inFlight, connections: inFlight })
        },
        SENDS_QUEUED_FOR_A_SOCKET_GIVE_UP_MS * 2
    )

    it.each(eachProtocolAndSend)(
        'over %s, sends each of %s on a new connection, also after the last send closed',
        async (protocol, kind) => {
            let answered = 0
            const ses = await sesPeer(protocol, (_request, response) => answerAccepted(response, `m-${++answered}`))
            transport = sesTransportFor({ endpoint: ses.endpoint })

            const first = await transport.send(sends[kind]())
            const second = await transport.send(sends[kind]())

            expect({ outcomes: [first.kind, second.kind], connections: ses.connections.size }).toEqual({
                outcomes: ['accepted', 'accepted'],
                connections: 2,
            })
        }
    )

    const endingsAfterTheRequest = [
        ['closes the connection', (socket: Socket): void => void socket.destroy()],
        ['resets the connection', (socket: Socket): void => void socket.resetAndDestroy()],
    ] as const

    it.each(endingsAfterTheRequest.flatMap(([ending, end]) => sendKinds.map((kind) => [ending, kind, end] as const)))(
        'when SES reads the request and %s, sends %s once and counts it as possibly sent, also when the caller passes a retry strategy',
        async (_ending, kind, endTheConnection) => {
            let requests = 0
            const port = await listen(
                createServer((request) => {
                    request.resume()
                    request.on('end', () => {
                        requests++
                        endTheConnection(request.socket)
                    })
                })
            )
            transport = sesTransportFor({ endpoint: `http://127.0.0.1:${port}` }, { retryStrategy: retriesTwice })
            const labels = { result: 'may_have_sent' }
            const before = await metricValue('cdp_ses_send_results_total', labels)

            const outcome = await transport.send(sends[kind]())

            expect({
                outcome: outcome.kind,
                requests,
                counted: (await metricValue('cdp_ses_send_results_total', labels)) - before,
            }).toEqual({ outcome: 'unknown', requests: 1, counted: 1 })
        }
    )

    const sesHostThatClosesEveryHandshake = async (): Promise<string> => {
        const port = await listen(createTcpServer((socket) => socket.destroy()))
        return `https://127.0.0.1:${port}`
    }

    const failuresBeforeTheRequestLeaves: [string, () => Promise<SesClientOptions>, string][] = [
        [
            'SES refuses the connection',
            () => Promise.resolve({ endpoint: ENDPOINT_THAT_REFUSES_CONNECTIONS }),
            'ECONNREFUSED',
        ],
        [
            'every address of the SES host refuses the connection',
            () => {
                lookupAnswers('ses.example.test', loopbackAddresses('127.0.0.1', '127.0.0.2'))
                return Promise.resolve({ endpoint: 'http://ses.example.test:1' })
            },
            'ECONNREFUSED 127.0.0.2:1',
        ],
        [
            'the SES host does not resolve',
            () => {
                lookupAnswers('ses.invalid', notFound)
                return Promise.resolve({ endpoint: 'http://ses.invalid' })
            },
            'ENOTFOUND',
        ],
        [
            'the kernel finds no route for the connection',
            () => Promise.resolve({ endpoint: 'https://255.255.255.255' }),
            'ENETUNREACH',
        ],
        [
            'SES closes the connection during the TLS handshake',
            async () => ({ endpoint: await sesHostThatClosesEveryHandshake() }),
            'secure TLS connection',
        ],
        [
            'the SES client gets no credentials',
            () =>
                Promise.resolve({
                    endpoint: ENDPOINT_THAT_REFUSES_CONNECTIONS,
                    credentials: () => Promise.reject(new Error('the credential provider failed')),
                }),
            'the credential provider failed',
        ],
    ]

    it.each(failuresBeforeTheRequestLeaves.flatMap((row) => sendKinds.map((kind) => [kind, ...row] as const)))(
        'counts %s as never reaching SES with the reason, when %s',
        async (kind, _name, options, reason) => {
            transport = sesTransportFor({ endpoint: '' }, await options())
            const labels = { result: 'never_reached_ses' }
            const before = await metricValue('cdp_ses_send_results_total', labels)

            const outcome = await transport.send(sends[kind]())

            expect({
                outcome: outcomeName(outcome),
                message: 'message' in outcome ? outcome.message : undefined,
                counted: (await metricValue('cdp_ses_send_results_total', labels)) - before,
            }).toEqual({ outcome: 'not_sent:never_reached_ses', message: expect.stringContaining(reason), counted: 1 })
        }
    )

    it.each([...sendKinds, 'an email of a team off the list'] as const)(
        'ends %s that never connects within the connection timeout of the AWS defaults mode, as never reaching SES',
        async (kind) => {
            lookupAnswers('ses.never-answers.test', () => {})
            process.env.AWS_DEFAULTS_MODE = 'in-region'
            try {
                transport = sesTransportFor({ endpoint: 'http://ses.never-answers.test' })

                const outcome = await transport.send(
                    kind === 'an email of a team off the list' ? { email, mode: 'pooled' } : sends[kind]()
                )

                expect({
                    outcome: outcomeName(outcome),
                    message: 'message' in outcome ? outcome.message : undefined,
                }).toEqual({
                    outcome: 'not_sent:never_reached_ses',
                    message: expect.stringContaining('did not establish a connection'),
                })
            } finally {
                delete process.env.AWS_DEFAULTS_MODE
            }
        },
        WITHOUT_A_CONNECTION_TIMEOUT_THE_SEND_HANGS_MS
    )

    const sesErrorHeaders = (errorType: string | undefined): Record<string, string> => ({
        'content-type': 'application/json',
        ...(errorType ? { 'x-amzn-errortype': errorType } : {}),
        connection: 'close',
    })

    const answerSesError = (response: ServerResponse, status: number, errorType: string | undefined): void => {
        response
            .writeHead(status, sesErrorHeaders(errorType))
            .end(JSON.stringify(errorType ? { message: errorType } : {}))
    }

    const sesAnswers: [string, number, string | undefined, Record<string, unknown>][] = [
        ['500', 500, 'InternalFailure', { kind: 'unknown', message: 'InternalFailure' }],
        [
            'a throttle',
            429,
            'TooManyRequestsException',
            {
                kind: 'not_sent',
                reason: 'throttled',
                errorName: 'TooManyRequestsException',
                message: 'TooManyRequestsException',
            },
        ],
        [
            'a throttle status without an error name',
            429,
            undefined,
            {
                kind: 'not_sent',
                reason: 'throttled',
                errorName: 'TooManyRequestsException',
                message: expect.any(String),
            },
        ],
        [
            'a refusal it does not name in its API',
            403,
            'AccessDeniedException',
            { kind: 'refused', errorName: 'AccessDeniedException', message: 'AccessDeniedException' },
        ],
    ]

    it.each(sesAnswers.flatMap((row) => sendKinds.map((kind) => [kind, ...row] as const)))(
        'ends %s after one request when SES answers %s',
        async (kind, _name, status, errorType, expectedOutcome) => {
            let requests = 0
            const port = await listen(
                createServer((request, response) => {
                    request.resume()
                    request.on('end', () => {
                        requests++
                        answerSesError(response, status, errorType)
                    })
                })
            )
            transport = sesTransportFor({ endpoint: `http://127.0.0.1:${port}` })

            const outcome = await transport.send(sends[kind]())

            expect({ outcome, requests }).toEqual({ outcome: expectedOutcome, requests: 1 })
        }
    )

    it.each([
        [
            'reschedules a throttle',
            429,
            'TooManyRequestsException',
            {
                kind: 'not_sent',
                reason: 'throttled',
                errorName: 'TooManyRequestsException',
                message: expect.any(String),
            },
        ],
        [
            'resends a refusal',
            400,
            'MessageRejected',
            { kind: 'not_sent', reason: 'before_deadline', cause: expect.anything() },
        ],
    ])(
        '%s whose error body stalls past the deadline of an email with files',
        async (_name, status, errorType, expectedOutcome) => {
            const deadline = new AbortController()
            const port = await listen(
                createServer((request, response) => {
                    request.resume()
                    request.on('end', () => {
                        response.writeHead(status, sesErrorHeaders(errorType))
                        response.write('{"message":')
                    })
                })
            )
            const emit = ClientRequest.prototype.emit
            jest.spyOn(ClientRequest.prototype, 'emit').mockImplementation(function (
                this: ClientRequest,
                event: string | symbol,
                ...args: unknown[]
            ) {
                if (event === 'response') {
                    setImmediate(() => deadline.abort())
                }
                return emit.call(this, event, ...args)
            })
            transport = sesTransportFor({ endpoint: `http://127.0.0.1:${port}` })

            const outcome = await transport.send({ ...withFiles, deadline: deadline.signal })

            expect(outcome).toEqual(expectedOutcome)
        }
    )

    it('reschedules an email whose deadline passes before its TLS handshake with SES completes', async () => {
        const deadline = new AbortController()
        const port = await listen(createTcpServer(() => deadline.abort()))
        transport = sesTransportFor({ endpoint: `https://127.0.0.1:${port}` })

        const outcome = await transport.send({ email, mode: 'one_attempt', deadline: deadline.signal })

        expect(outcome).toEqual({ kind: 'not_sent', reason: 'before_deadline', cause: expect.anything() })
    })

    it.each(['http', 'https'] as const)(
        'over %s, never resends an email SES read before its deadline passed',
        async (protocol) => {
            const deadline = new AbortController()
            const ses = await sesPeer(protocol, () => deadline.abort())
            transport = sesTransportFor({ endpoint: ses.endpoint })

            const outcome = await transport.send({ email, mode: 'one_attempt', deadline: deadline.signal })

            expect(outcome).toEqual({ kind: 'unknown', message: expect.any(String) })
        }
    )

    describe('an email of a team off the one-attempt list', () => {
        const pooledSend = { email, mode: 'pooled' as const }

        it('sends each email on the same pooled connection', async () => {
            let answered = 0
            const ses = await sesPeer('https', (_request, response) => answerAccepted(response, `m-${++answered}`))
            transport = sesTransportFor({ endpoint: ses.endpoint })

            const first = await transport.send(pooledSend)
            const second = await transport.send(pooledSend)

            expect({ outcomes: [first.kind, second.kind], connections: ses.connections.size }).toEqual({
                outcomes: ['accepted', 'accepted'],
                connections: 1,
            })
        })

        const SES = ['127.0.0.1']
        const NOTHING_LISTENS = ['127.0.0.2', '127.0.0.3']
        const internalFailure = [500, 'InternalFailure'] as const
        const throttle = [429, 'TooManyRequestsException'] as const
        const accepted = [200, ''] as const
        const throttledRetryOfAPossiblySentEmail = {
            kind: 'unknown',
            message:
                'SES throttled a retry after an earlier attempt that may have sent the email, so it is not sent again.',
        }
        const unsentRetryOfAPossiblySentEmail = {
            kind: 'unknown',
            message:
                'A retry never reached SES, after an earlier attempt that may have sent the email, so it is not sent again.',
        }

        it.each([
            [
                'answers 500, then accepts the retry',
                [SES],
                [internalFailure, accepted],
                { kind: 'accepted', messageId: 'm-2' },
                0,
                0,
            ],
            [
                'answers 500, then throttles both retries',
                [SES],
                [internalFailure, throttle, throttle],
                throttledRetryOfAPossiblySentEmail,
                1,
                1,
            ],
            [
                'answers 500, every address refuses the next connection, then SES throttles the last retry',
                [SES, NOTHING_LISTENS, SES],
                [internalFailure, throttle],
                throttledRetryOfAPossiblySentEmail,
                1,
                1,
            ],
            [
                'answers 500, then every address refuses both retries',
                [SES, NOTHING_LISTENS],
                [internalFailure],
                unsentRetryOfAPossiblySentEmail,
                1,
                0,
            ],
            [
                'every address refuses the first connection, then SES throttles both retries',
                [NOTHING_LISTENS, SES],
                [throttle, throttle],
                {
                    kind: 'not_sent',
                    reason: 'throttled',
                    errorName: 'TooManyRequestsException',
                    message: 'TooManyRequestsException',
                },
                0,
                1,
            ],
        ] as const)(
            'when SES %s, retries as the SDK does and ends as the attempts that may have reached SES say',
            async (
                _name,
                addressesForEachLookup,
                answers,
                expectedOutcome,
                countedAsMayHaveSent,
                countedAsThrottled
            ) => {
                const requests: number[] = []
                const port = await listen(
                    createServer((request, response) => {
                        request.resume()
                        request.on('end', () => {
                            const [status, errorType] = answers[requests.length]
                            requests.push(status)
                            if (status === 200) {
                                answerAccepted(response, `m-${requests.length}`)
                            } else {
                                answerSesError(response, status, errorType)
                            }
                        })
                    })
                )
                let lookups = 0
                lookupAnswers('ses.example.test', (options, callback) =>
                    loopbackAddresses(
                        ...addressesForEachLookup[Math.min(lookups++, addressesForEachLookup.length - 1)]
                    )(options, callback)
                )
                transport = sesTransportFor(
                    { endpoint: `http://ses.example.test:${port}` },
                    { retryStrategy: retriesTwice }
                )
                const labels = { result: 'may_have_sent' }
                const throttleLabels = { error_code: 'TooManyRequestsException' }
                const before = await metricValue('cdp_ses_send_results_total', labels)
                const throttlesBefore = await metricValue('cdp_ses_throttle_responses_total', throttleLabels)

                const outcome = await transport.send(pooledSend)

                expect({
                    outcome,
                    answered: requests,
                    counted: (await metricValue('cdp_ses_send_results_total', labels)) - before,
                    throttles:
                        (await metricValue('cdp_ses_throttle_responses_total', throttleLabels)) - throttlesBefore,
                }).toEqual({
                    outcome: expectedOutcome,
                    answered: answers.map(([status]) => status),
                    counted: countedAsMayHaveSent,
                    throttles: countedAsThrottled,
                })
            }
        )
    })

    describe('send duration client mode label', () => {
        it.each([
            ['plain one-attempt send', { email, mode: 'one_attempt' as const }, 'false', 'one_attempt'],
            ['plain pooled send', { email, mode: 'pooled' as const }, 'false', 'pooled'],
            ['attachment send', withFiles, 'true', 'one_attempt'],
        ] as const)('labels cdp_ses_send_duration_ms for a %s', async (_name, send, withFilesLabel, mode) => {
            const { endpoint } = await sesPeer('http', (_request, response) => answerAccepted(response, 'm-mode'))
            transport = sesTransportFor({ endpoint })
            const labels = { result: 'success', with_files: withFilesLabel, mode }
            const before = await metricValue('cdp_ses_send_duration_ms', labels, 'cdp_ses_send_duration_ms_count')

            const outcome = await transport.send(send)

            expect(outcome).toEqual({ kind: 'accepted', messageId: 'm-mode' })
            expect(await metricValue('cdp_ses_send_duration_ms', labels, 'cdp_ses_send_duration_ms_count')).toBe(
                before + 1
            )
        })
    })
})
