import { combineUrl } from 'kea-router'

import { dayjs } from 'lib/dayjs'

import { traceLookupDateRange, tracingUrlForRecording, tracingUrlForService } from './traceLinks'

describe('traceLinks', () => {
    it('traceLookupDateRange bounds the lookup to ±1h around the hint', () => {
        expect(traceLookupDateRange('2026-06-11T08:00:00.000Z')).toEqual({
            date_from: '2026-06-11T07:00:00.000Z',
            date_to: '2026-06-11T09:00:00.000Z',
        })
    })

    describe('tracingUrlForService', () => {
        const paramsOf = (url: string): Record<string, any> => combineUrl(url).searchParams

        it('carries the service as a list, so a name with a comma stays one service', () => {
            // tracingSceneLogic reads this back through parseTagsFilter, which splits a bare
            // string on commas — 'checkout,v2' would arrive as two services.
            expect(paramsOf(tracingUrlForService('checkout,v2')).serviceNames).toEqual(['checkout,v2'])
        })

        it('carries the window the caller was looking at', () => {
            const url = tracingUrlForService('checkout', { dateRange: { date_from: '-30m', date_to: null } })
            expect(JSON.parse(paramsOf(url).dateRange)).toEqual({ date_from: '-30m', date_to: null })
        })

        it('omits the window when the caller has none', () => {
            expect(paramsOf(tracingUrlForService('checkout'))).not.toHaveProperty('dateRange')
        })
    })

    describe('tracingUrlForRecording', () => {
        it('scopes to the session over the recording padded by five minutes each side', () => {
            const url = tracingUrlForRecording(
                '0192-session-id',
                dayjs('2026-06-11T08:00:00.000Z'),
                dayjs('2026-06-11T09:00:00.000Z')
            )
            const params = combineUrl(url).searchParams
            expect(params.sessionId).toEqual('0192-session-id')
            expect(JSON.parse(params.dateRange)).toEqual({
                date_from: '2026-06-11T07:55:00.000Z',
                date_to: '2026-06-11T09:05:00.000Z',
            })
        })
    })
})
