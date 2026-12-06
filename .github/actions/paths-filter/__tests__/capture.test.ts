import {captureEvent} from '../src/capture'

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const MILLISECOND_TIMESTAMP = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/
const EVENT = {event: 'posthog-ci-reuse-decision', distinctId: 'PostHog/posthog', properties: {reused: true}}

interface SentRequest {
  url: string
  headers: Record<string, string>
  body: {created_at: string; batch: {event: string; uuid: string; distinct_id: string; timestamp: string}[]}
}

function mockCapture(answer: (uuid: string) => Response): SentRequest[] {
  const sent: SentRequest[] = []
  jest.spyOn(global, 'fetch').mockImplementation(async (url, init) => {
    const request = {
      url: String(url),
      headers: init?.headers as Record<string, string>,
      body: JSON.parse(String(init?.body))
    }
    sent.push(request)
    return answer(request.body.batch[0].uuid)
  })
  return sent
}

const resultFor = (result: string, details?: string) => (uuid: string) =>
  new Response(JSON.stringify({results: {[uuid]: {result, details}}}), {status: 200})

describe('captureEvent', () => {
  afterEach(() => jest.restoreAllMocks())

  it('sends one event as a capture v1 batch with the required headers', async () => {
    const sent = mockCapture(resultFor('ok'))

    await captureEvent('phc_test', EVENT, 2000)

    expect(sent).toHaveLength(1)
    const [{url, headers, body}] = sent
    expect(url).toBe('https://us.i.posthog.com/i/v1/analytics/events')
    expect(headers).toMatchObject({
      Authorization: 'Bearer phc_test',
      'Content-Type': 'application/json',
      'User-Agent': 'posthog-paths-filter/1.0.0',
      'PostHog-Sdk-Info': 'posthog-paths-filter/1.0.0',
      'PostHog-Attempt': '1'
    })
    expect(headers['PostHog-Request-Id']).toMatch(UUID)
    expect(headers['PostHog-Request-Timestamp']).toMatch(MILLISECOND_TIMESTAMP)
    expect(body).toEqual({
      created_at: headers['PostHog-Request-Timestamp'],
      batch: [
        {
          event: 'posthog-ci-reuse-decision',
          uuid: expect.stringMatching(UUID),
          distinct_id: 'PostHog/posthog',
          timestamp: headers['PostHog-Request-Timestamp'],
          properties: {reused: true}
        }
      ]
    })
    expect(body.batch[0].uuid).not.toBe(headers['PostHog-Request-Id'])
  })

  test.each([
    ['ok', resultFor('ok'), null],
    ['a warning, which capture stored', resultFor('warning', 'personless'), null],
    [
      'a body it cannot parse',
      () => new Response('not json', {status: 200}),
      'capture unconfirmed (unreadable response)'
    ],
    [
      'no result for the event',
      () => new Response('{"results":{}}', {status: 200}),
      'capture unconfirmed (no result for the event)'
    ],
    ['a reason that is not a reason code', resultFor('drop', 'bad\n::set-output'), 'capture drop (no details)'],
    ['a dropped event', resultFor('drop', 'invalid_options'), 'capture drop (invalid_options)'],
    ['an event to retry', resultFor('retry', 'kafka_unavailable'), 'capture retry (kafka_unavailable)'],
    ['a drop without details', resultFor('drop'), 'capture drop (no details)'],
    ['a failed request', () => new Response('bad header', {status: 400}), 'capture 400']
  ])('reports %s', async (_case, answer, error) => {
    mockCapture(answer)

    const sending = captureEvent('phc_test', EVENT, 2000)

    await (error ? expect(sending).rejects.toThrow(error) : expect(sending).resolves.toBeUndefined())
  })
})
