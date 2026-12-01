import { randomBytes } from 'crypto'

import { PluginEvent } from '~/plugin-scaffold'

import { LegacyTransformationPluginMeta } from '../../types'
import { processEvent, setupPlugin } from './index'

let meta: LegacyTransformationPluginMeta

const createEvent = (event: Partial<PluginEvent>): PluginEvent =>
    ({
        distinct_id: '1',
        event: '$pageview',
        properties: {
            $current_url: 'http://www.google.com',
            ...event.properties,
        },
        ...event,
    }) as unknown as PluginEvent

beforeEach(() => {
    meta = {
        global: {},
        config: {
            percentage: '100',
        },
    } as unknown as LegacyTransformationPluginMeta
})

test('processEvent filters event', () => {
    setupPlugin(meta)

    for (let i = 0; i < 100; i++) {
        const event0 = createEvent({ distinct_id: randomBytes(10).toString('hex') })
        const event1 = processEvent(event0, meta)
        expect(event1).toEqual(event0)
    }
})

test('processEvent filters 0 events at 0 percent', () => {
    meta.config.percentage = '0'

    setupPlugin(meta)

    const event0 = createEvent({ event: 'blah' })

    for (let i = 0; i < 100; i++) {
        const event1 = processEvent(event0, meta)
        expect(event1).toBeNull()
    }
})

test('processEvent filters same events at different increasing percent', () => {
    const event0 = createEvent({ distinct_id: '1' })

    for (let i = 0; i < 5; i++) {
        meta.config.percentage = (i * 10).toString()

        setupPlugin(meta)

        const event1 = processEvent(event0, meta)
        expect(event1).toBeNull()
    }

    for (let i = 5; i <= 10; i++) {
        meta.config.percentage = (i * 10).toString()

        setupPlugin(meta)

        const event1 = processEvent(event0, meta)
        expect(event1).toEqual(event0)
    }
})

test('processEvent filters events based on triggering events', () => {
    const event0 = createEvent({ event: 'blah', distinct_id: '1' })

    for (let i = 0; i < 5; i++) {
        meta.config.percentage = (i * 10).toString()
        meta.config.triggeringEvents = 'blah,$pageview'

        setupPlugin(meta)

        const event1 = processEvent(event0, meta)
        expect(event1).toBeNull()
    }

    for (let i = 0; i < 5; i++) {
        meta.config.percentage = (i * 10).toString()
        meta.config.triggeringEvents = '$pageview'

        setupPlugin(meta)

        const event1 = processEvent(event0, meta)
        expect(event1).toEqual(event0)
    }
})
