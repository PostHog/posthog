import { combineUrl, router } from 'kea-router'

import api from 'lib/api'

import { initKeaTests } from '~/test/init'
import { FilterLogicalOperator, PropertyFilterType, PropertyOperator } from '~/types'

import { traceLookupDateRange, tracingUrlForService, tracingUrlForSession } from './traceLinks'
import { TRACING_SCENE_VIEWER_ID, tracingFiltersLogic } from './tracingFiltersLogic'
import { tracingSceneLogic } from './tracingSceneLogic'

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

    describe('tracingUrlForSession', () => {
        let sceneLogic: ReturnType<typeof tracingSceneLogic.build> | undefined

        beforeEach(() => {
            initKeaTests()
            jest.spyOn(api.tracing, 'listSpans').mockResolvedValue({ results: [], hasMore: false })
            jest.spyOn(api.tracing, 'sparkline').mockResolvedValue({ results: [] })
            jest.spyOn(api.tracing, 'count').mockResolvedValue({ count: 0, traceCount: 0 })
            jest.spyOn(api.tracing, 'aggregate').mockResolvedValue({ results: [], compare: null })
            jest.spyOn(api.tracing, 'durationHistogram').mockResolvedValue({ results: [] })
        })

        afterEach(() => {
            sceneLogic?.unmount()
            jest.restoreAllMocks()
        })

        it('opens the tracing scene filtered to the session and the window', () => {
            // A link the scene can't decode opens tracing unfiltered, which shows other sessions' spans.
            const dateRange = { date_from: '2026-06-11T07:55:00.000Z', date_to: '2026-06-11T09:05:00.000Z' }
            router.actions.push(tracingUrlForSession('0192-session-id', { dateRange }))
            sceneLogic = tracingSceneLogic()
            sceneLogic.mount()

            const filters = tracingFiltersLogic({ id: TRACING_SCENE_VIEWER_ID }).values
            expect(filters.dateRange).toEqual(dateRange)
            expect(filters.filterGroup).toEqual({
                type: FilterLogicalOperator.And,
                values: [
                    {
                        type: FilterLogicalOperator.And,
                        values: [
                            {
                                type: PropertyFilterType.SpanAttribute,
                                key: 'sessionId',
                                operator: PropertyOperator.Exact,
                                value: ['0192-session-id'],
                            },
                        ],
                    },
                ],
            })
        })
    })
})
