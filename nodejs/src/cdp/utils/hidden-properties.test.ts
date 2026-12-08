import { AllowedHiddenProperty, HogFunctionInvocationGlobals } from '../types'
import { HiddenPropertiesStripper, HiddenProperty } from './hidden-properties'

const EVENT = 1
const PERSON = 2
const GROUP = 3

const team = { person_display_name_properties: null }

const globals = (): HogFunctionInvocationGlobals => ({
    project: { id: 1, name: 'Project', url: 'http://localhost/project/1' },
    event: {
        uuid: 'event-uuid',
        event: '$identify',
        distinct_id: 'distinct-id',
        elements_chain: '',
        timestamp: '2026-01-01T00:00:00Z',
        url: 'http://localhost/project/1/events/event-uuid',
        properties: {
            plan: 'pro',
            secret: 'event-secret',
            'nested.child': 'flat-dotted',
            nested: { child: 'nested-child', other: 'kept' },
            list: [{ secret: 'in-array', kept: 1 }],
            $set: { email: 'set@example.com', name: 'Set Name' },
            $set_once: { email: 'once@example.com' },
            $feature_flags: { 'hidden-flag': true, 'visible-flag': 'variant' },
            '$feature/hidden-flag': true,
        },
    },
    person: {
        id: 'person-id',
        name: 'person@example.com',
        url: 'http://localhost/person/distinct-id',
        properties: { email: 'person@example.com', name: 'Person Name', country: 'NZ' },
    },
    groups: {
        company: {
            id: 'company-key',
            type: 'company',
            index: 0,
            url: 'http://localhost/groups/0/company-key',
            properties: { revenue: 100, industry: 'retail' },
        },
        team: {
            id: 'team-key',
            type: 'team',
            index: 1,
            url: 'http://localhost/groups/1/team-key',
            properties: { revenue: 5 },
        },
    },
})

const hidden: HiddenProperty[] = [
    { name: 'secret', type: EVENT, group_type_index: null },
    { name: 'nested.child', type: EVENT, group_type_index: null },
    { name: '$feature/hidden-flag', type: EVENT, group_type_index: null },
    { name: 'email', type: PERSON, group_type_index: null },
    { name: 'revenue', type: GROUP, group_type_index: 0 },
]

const strip = (allowed: AllowedHiddenProperty[] | null): HogFunctionInvocationGlobals =>
    new HiddenPropertiesStripper(hidden, team).strip(globals(), { allowed_hidden_properties: allowed })

describe('HiddenPropertiesStripper', () => {
    it('removes every hidden property the function may not receive, wherever the data carries it', () => {
        const result = strip([])

        expect(result.event.properties).toEqual({
            plan: 'pro',
            nested: { other: 'kept' },
            // Queries only hide a property by its path, so a same-named key elsewhere stays.
            list: [{ secret: 'in-array', kept: 1 }],
            $set: { name: 'Set Name' },
            $set_once: {},
            $feature_flags: { 'visible-flag': 'variant' },
        })
        expect(result.person).toEqual({
            ...globals().person,
            properties: { name: 'Person Name', country: 'NZ' },
            name: 'Person Name',
        })
        expect(result.groups!.company.properties).toEqual({ industry: 'retail' })
        // Another group type's property with the same name is a different property.
        expect(result.groups!.team.properties).toEqual({ revenue: 5 })
    })

    it('falls back to the distinct id when the display name property is hidden and nothing else names the person', () => {
        const stripper = new HiddenPropertiesStripper([{ name: 'email', type: PERSON, group_type_index: null }], team)
        const input = globals()
        input.person!.properties = { email: 'person@example.com' }

        const result = stripper.strip(input, { allowed_hidden_properties: [] })

        expect(result.person!.name).toEqual('distinct-id')
    })

    it.each([
        ['no allow list', null],
        [
            'an allow list of every hidden property',
            [
                { name: 'secret', type: 'event' },
                { name: 'nested.child', type: 'event' },
                { name: '$feature/hidden-flag', type: 'event' },
                { name: 'email', type: 'person' },
                { name: 'revenue', type: 'group', group_type_index: 0 },
            ],
        ],
    ] as [string, AllowedHiddenProperty[] | null][])('keeps everything with %s', (_, allowed) => {
        expect(strip(allowed)).toEqual(globals())
    })

    it('keeps only the allowed hidden properties', () => {
        const result = strip([{ name: 'email', type: 'person' }])

        expect(result.person!.properties).toEqual(globals().person!.properties)
        expect(result.event.properties.$set).toEqual(globals().event.properties.$set)
        expect(result.event.properties.secret).toBeUndefined()
        expect(result.groups!.company.properties).toEqual({ industry: 'retail' })
    })

    it('does not treat an allowed property of another type or group type as allowed', () => {
        const result = strip([
            { name: 'email', type: 'event' },
            { name: 'revenue', type: 'group', group_type_index: 1 },
        ])

        expect(result.person!.properties.email).toBeUndefined()
        expect(result.groups!.company.properties.revenue).toBeUndefined()
    })

    it('strips a group update the same way whether or not the groups were loaded', () => {
        // A stored job carries no loaded groups, so this has to match what the job was queued with.
        const update = (withGroups: boolean): HogFunctionInvocationGlobals => {
            const { groups, ...rest } = globals()
            return {
                ...rest,
                ...(withGroups ? { groups } : {}),
                event: {
                    ...rest.event,
                    event: '$groupidentify',
                    properties: { $group_type: 'team', $group_set: { revenue: 5, industry: 'retail' } },
                },
            }
        }
        const stripper = new HiddenPropertiesStripper(hidden, team)

        const loaded = stripper.strip(update(true), { allowed_hidden_properties: [] })
        const stored = stripper.strip(update(false), { allowed_hidden_properties: [] })

        expect(loaded.event.properties.$group_set).toEqual({ industry: 'retail' })
        expect(stored.event.properties.$group_set).toEqual({ industry: 'retail' })
    })

    it('changes nothing when stripping data that was already stripped', () => {
        const stripper = new HiddenPropertiesStripper(hidden, team)
        const once = stripper.strip(globals(), { allowed_hidden_properties: [] })

        expect(stripper.strip(once, { allowed_hidden_properties: [] })).toBe(once)
    })
})
