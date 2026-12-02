import { mockInternalFetch } from '~/tests/helpers/mocks/request.mock'

import { DateTime } from 'luxon'

import { parseJSON } from '~/common/utils/json-parse'
import { logger } from '~/common/utils/logger'

import { InternalCaptureConfig, InternalCaptureService } from './internal-capture'

const config = (teams: string): InternalCaptureConfig => ({
    CAPTURE_INTERNAL_URL: 'http://localhost:8010/capture',
    CAPTURE_AI_INTERNAL_URL: '',
    CDP_CAPTURE_V1_TEAMS: teams,
})

describe('InternalCaptureService', () => {
    let service: InternalCaptureService
    beforeEach(() => {
        mockInternalFetch.mockClear()
        mockInternalFetch.mockResolvedValue({
            status: 200,
            headers: {},
            json: () => Promise.resolve({}),
            text: () => Promise.resolve(''),
            dump: () => Promise.resolve(),
        })
        service = new InternalCaptureService(config(''))
        const fixedTime = DateTime.fromObject({ year: 2025, month: 1, day: 1 }, { zone: 'UTC' })
        jest.spyOn(Date, 'now').mockReturnValue(fixedTime.toMillis())
    })
    it('should capture an event', async () => {
        await service.capture({
            team_id: 1,
            team_token: 'token',
            event: 'event-name',
            distinct_id: 'distinct-id',
            properties: {},
        })
        const { uuid, ...rest } = parseJSON(mockInternalFetch.mock.calls[0][1].body)
        expect(uuid).toMatch(/^[0-9a-f-]{36}$/)
        mockInternalFetch.mock.calls[0][1].body = JSON.stringify(rest)
        expect(mockInternalFetch.mock.calls).toMatchInlineSnapshot(
            `
            [
              [
                "http://localhost:8010/capture",
                {
                  "body": "{"api_key":"token","timestamp":"2025-01-01T00:00:00.000Z","distinct_id":"distinct-id","sent_at":"2025-01-01T00:00:00.000Z","event":"event-name","properties":{"$geoip_disable":true,"capture_internal":true,"$ignore_sent_at":true}}",
                  "headers": {
                    "Content-Type": "application/json",
                  },
                  "method": "POST",
                },
              ],
            ]
        `
        )
    })

    it.each([
        ['a client ip', { $ip: '203.0.113.7' }, { $ip: '203.0.113.7' }],
        ['a caller opt-in', { $geoip_disable: false }, { $geoip_disable: false }],
    ])('leaves geoip to the event when it has %s', async (_name, properties, expected) => {
        await service.capture({
            team_id: 1,
            team_token: 'token',
            event: 'event-name',
            distinct_id: 'distinct-id',
            properties,
        })
        expect(parseJSON(mockInternalFetch.mock.calls[0][1].body).properties).toEqual({
            ...expected,
            capture_internal: true,
            $ignore_sent_at: true,
        })
    })

    it('should allow some overrides', async () => {
        await service.capture({
            team_id: 1,
            team_token: 'token',
            event: 'event-name',
            timestamp: '2025-03-03T03:03:03.000Z',
            distinct_id: 'distinct-id',
            properties: {
                capture_internal: false,
                foo: 'bar',
            },
        })
        expect(parseJSON(mockInternalFetch.mock.calls[0][1].body)).toMatchInlineSnapshot(
            { uuid: expect.any(String) },
            `
            {
              "api_key": "token",
              "distinct_id": "distinct-id",
              "event": "event-name",
              "properties": {
                "$geoip_disable": true,
                "$ignore_sent_at": true,
                "capture_internal": true,
                "foo": "bar",
              },
              "sent_at": "2025-01-01T00:00:00.000Z",
              "timestamp": "2025-03-03T03:03:03.000Z",
              "uuid": Any<String>,
            }
        `
        )
    })

    it.each([
        ['a listed team', '1', 'http://localhost:8010/i/v1/analytics/events'],
        ['every team', '*', 'http://localhost:8010/i/v1/analytics/events'],
        ['another team only', '2', 'http://localhost:8010/capture'],
        ['no team', '', 'http://localhost:8010/capture'],
    ])('sends to capture v1 when CDP_CAPTURE_V1_TEAMS names %s', async (_name, teams, url) => {
        service = new InternalCaptureService(config(teams))
        await service.capture({ team_id: 1, team_token: 'token', event: 'event-name', distinct_id: 'distinct-id' })
        expect(mockInternalFetch.mock.calls.map((call) => call[0])).toEqual([url])
    })

    describe('retry', () => {
        const event = { team_id: 1, team_token: 'token', event: 'event-name', distinct_id: 'distinct-id' }
        const response = (status: number) => ({
            status,
            headers: {},
            json: () => Promise.resolve({}),
            text: () => Promise.resolve(''),
            dump: () => Promise.resolve(),
        })
        const sentBodies = (): string[] => mockInternalFetch.mock.calls.map((call) => call[1].body)

        beforeEach(() => {
            jest.useFakeTimers()
        })
        afterEach(() => {
            jest.useRealTimers()
        })

        it.each([
            ['a socket error', () => mockInternalFetch.mockRejectedValueOnce(new Error('other side closed'))],
            ['a 5xx', () => mockInternalFetch.mockResolvedValueOnce(response(503))],
        ])('retries %s once with the same body', async (_name, failFirst) => {
            failFirst()
            const pending = service.capture(event)
            await jest.runAllTimersAsync()
            await pending
            const [first, second, ...rest] = sentBodies()
            expect(rest).toEqual([])
            expect(parseJSON(first).uuid).toMatch(/^[0-9a-f-]{36}$/)
            expect(second).toBe(first)
        })

        it('returns the 5xx with a warning when the retry fails too', async () => {
            const warn = jest.spyOn(logger, 'warn')
            mockInternalFetch.mockResolvedValue(response(503))
            const pending = service.capture(event)
            await jest.runAllTimersAsync()
            await pending
            expect(mockInternalFetch).toHaveBeenCalledTimes(2)
            expect(warn).toHaveBeenCalledWith('Internal capture event rejected', { status: 503 })
        })

        it('does not retry a 4xx', async () => {
            mockInternalFetch.mockResolvedValueOnce(response(400))
            await service.capture(event)
            expect(mockInternalFetch).toHaveBeenCalledTimes(1)
        })

        it('throws after the second socket error', async () => {
            mockInternalFetch.mockRejectedValue(new Error('other side closed'))
            const assertion = expect(service.capture(event)).rejects.toThrow('other side closed')
            await jest.runAllTimersAsync()
            await assertion
            expect(mockInternalFetch).toHaveBeenCalledTimes(2)
        })
    })
})
