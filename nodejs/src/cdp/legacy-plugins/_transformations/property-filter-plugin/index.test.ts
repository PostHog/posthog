import { PluginEvent } from '~/plugin-scaffold'

import { LegacyTransformationPluginMeta } from '../../types'
import { processEvent, setupPlugin } from './index'

const createEvent = (event: Partial<PluginEvent>): PluginEvent =>
    ({
        distinct_id: '1',
        event: '$pageview',
        properties: {
            ...event.properties,
        },
        ...event,
    }) as unknown as PluginEvent

const global = {
    propertiesToFilter: [
        'gender',
        '$set.gender',
        '$set.age',
        'foo.bar.baz.one',
        'nonExisting',
        '$set.$not_in_props',
        'no-such.with-dot',
    ],
}

const meta: LegacyTransformationPluginMeta = {
    global,
    config: {},
} as unknown as LegacyTransformationPluginMeta

const properties = {
    properties: {
        name: 'Mr. Hog',
        gender: 'male',
        age: 12,
        $set: {
            age: 35,
            pet: 'dog',
            firstName: 'Post',
            gender: 'female',
        },
        foo: {
            bar: {
                baz: {
                    one: 'one',
                    two: 'two',
                },
            },
        },
    },
}

test('event properties are filtered', () => {
    const event = processEvent(createEvent(properties), meta)
    expect(event.properties).not.toHaveProperty('gender')
    expect(event.properties.$set).not.toHaveProperty('age')
    expect(event.properties.foo.bar.baz).not.toHaveProperty('one')
    expect(event.properties).toHaveProperty('name')
    expect(event.properties).toHaveProperty('$set')
    expect(event.properties).toHaveProperty('foo')
    expect(event.properties.$set).toHaveProperty('firstName', 'Post')
    expect(event.properties.foo.bar.baz).toHaveProperty('two', 'two')
    expect(event.properties).toEqual({
        name: 'Mr. Hog',
        age: 12,
        $set: {
            pet: 'dog',
            firstName: 'Post',
        },
        foo: {
            bar: {
                baz: {
                    two: 'two',
                },
            },
        },
    })
})

const emptyProperties = {}

test('event properties are empty when no properties are given', () => {
    const event = processEvent(createEvent(emptyProperties), meta)

    expect(event.properties).not.toHaveProperty('$set')
    expect(event.properties).not.toHaveProperty('foo')
})

test.each(['__proto__.hasOwnProperty', 'constructor.prototype.toString'])(
    'a filter path through %s leaves the built-in prototype intact',
    (propertyToFilter) => {
        const { hasOwnProperty, toString } = Object.prototype
        const event = processEvent(createEvent({ properties: { name: 'Mr. Hog', gender: 'male' } }), {
            ...meta,
            global: { propertiesToFilter: [propertyToFilter, 'gender'] },
        } as unknown as LegacyTransformationPluginMeta)

        expect(event.properties).toEqual({ name: 'Mr. Hog' })
        expect(Object.prototype.hasOwnProperty).toBe(hasOwnProperty)
        expect(Object.prototype.toString).toBe(toString)
    }
)

test('properties listed with spaces after the commas are all filtered', () => {
    const spacedMeta = {
        config: { properties: '$ip, gender , $set.age' },
        global: {},
    } as unknown as LegacyTransformationPluginMeta
    setupPlugin(spacedMeta)

    const event = processEvent(
        createEvent({
            ip: '127.0.0.1',
            properties: { $ip: '127.0.0.1', gender: 'male', name: 'Mr. Hog', $set: { age: 35 } },
        }),
        spacedMeta
    )

    expect(event.ip).toBeNull()
    expect(event.properties).toEqual({ name: 'Mr. Hog', $set: {} })
})

test('empty entries from a trailing comma do not delete an empty-string property', () => {
    const trailingCommaMeta = {
        config: { properties: '$ip, ' },
        global: {},
    } as unknown as LegacyTransformationPluginMeta
    setupPlugin(trailingCommaMeta)

    const event = processEvent(
        createEvent({
            ip: '127.0.0.1',
            properties: { $ip: '127.0.0.1', '': 'keep me', name: 'Mr. Hog' },
        }),
        trailingCommaMeta
    )

    expect(event.ip).toBeNull()
    expect(event.properties).toEqual({ '': 'keep me', name: 'Mr. Hog' })
})
