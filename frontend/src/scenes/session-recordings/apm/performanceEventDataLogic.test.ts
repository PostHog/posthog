import { matchWebVitalsEvents } from 'scenes/session-recordings/apm/performanceEventDataLogic'

import { PerformanceEvent, RecordingEventType } from '~/types'

function performanceEvent(entryType: string, name: string, timestamp: number): PerformanceEvent {
    return { uuid: `${entryType}-${timestamp}`, entry_type: entryType, name, timestamp } as PerformanceEvent
}

function webVitalsEvent(url: string, timestamp: number): RecordingEventType {
    return {
        id: `web-vitals-${timestamp}`,
        event: '$web_vitals',
        timestamp: new Date(timestamp).toISOString(),
        properties: { $current_url: url, $web_vitals_INP_value: 40 },
    } as unknown as RecordingEventType
}

function pageLoad(url: string, timestamp: number): PerformanceEvent[] {
    return [
        performanceEvent('navigation', url, timestamp),
        performanceEvent('resource', `${url}/app.js`, timestamp + 50),
    ]
}

function webVitalsByPage(events: PerformanceEvent[]): Record<string, string[]> {
    return Object.fromEntries(
        events
            .filter((event) => event.entry_type === 'navigation')
            .map((event) => [`${event.name}@${event.timestamp}`, [...(event.web_vitals ?? [])].map((e) => e.id)])
    )
}

describe('matchWebVitalsEvents', () => {
    it('keeps a web vitals event sent after the next page started with the page it measured', () => {
        const performanceEvents = [
            ...pageLoad('https://example.com/a', 1000),
            ...pageLoad('https://example.com/b', 2000),
            ...pageLoad('https://example.com/c', 3000),
        ]
        // INP is sent when the page is hidden, which is after the next navigation started
        const webVitals = [
            webVitalsEvent('https://example.com/a', 2100),
            webVitalsEvent('https://example.com/b', 3100),
            webVitalsEvent('https://example.com/c', 3500),
        ]

        expect(webVitalsByPage(matchWebVitalsEvents(performanceEvents, webVitals))).toEqual({
            'https://example.com/a@1000': ['web-vitals-2100'],
            'https://example.com/b@2000': ['web-vitals-3100'],
            'https://example.com/c@3000': ['web-vitals-3500'],
        })
    })

    it('stops counting a late web vitals event once the grace period after the next page has passed', () => {
        const performanceEvents = [
            ...pageLoad('https://example.com/a', 1000),
            ...pageLoad('https://example.com/b', 2000),
        ]
        const webVitals = [webVitalsEvent('https://example.com/a', 2000 + 30_000 + 1)]

        expect(webVitalsByPage(matchWebVitalsEvents(performanceEvents, webVitals))).toEqual({
            'https://example.com/a@1000': [],
            'https://example.com/b@2000': [],
        })
    })

    it('ends a page at the next navigation to the same URL', () => {
        const performanceEvents = [
            ...pageLoad('https://example.com/a', 1000),
            ...pageLoad('https://example.com/b', 2000),
            ...pageLoad('https://example.com/a', 3000),
        ]
        const webVitals = [webVitalsEvent('https://example.com/a', 1500), webVitalsEvent('https://example.com/a', 3500)]

        expect(webVitalsByPage(matchWebVitalsEvents(performanceEvents, webVitals))).toEqual({
            'https://example.com/a@1000': ['web-vitals-1500'],
            'https://example.com/b@2000': [],
            'https://example.com/a@3000': ['web-vitals-3500'],
        })
    })
})
