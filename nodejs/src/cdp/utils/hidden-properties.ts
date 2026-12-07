import { Team } from '../../types'
import { AllowedHiddenProperty, HogFunctionInvocationGlobals, HogFunctionType } from '../types'
import { getPersonDisplayName } from '../utils'

/**
 * A property that a property access rule hides from at least one member of the project. The type is the
 * `PropertyDefinition.Type` value, as Django stores it.
 */
export type HiddenProperty = {
    name: string
    type: number
    group_type_index: number | null
}

const PROPERTY_TYPES: Record<number, AllowedHiddenProperty['type']> = {
    1: 'event',
    2: 'person',
    3: 'group',
    4: 'session',
}

// Identify events carry person properties inside these event properties.
const PERSON_PROPERTY_CONTAINERS = ['$set', '$set_once']
const FEATURE_FLAG_PROPERTY_PREFIX = '$feature/'

/**
 * A tree of dot-separated paths to drop, the same as the `JSONDropKeys` UDF that hides these properties in
 * queries. A null child marks the end of a path.
 */
type KeyTree = Map<string, KeyTree | null>

function buildKeyTree(paths: Iterable<string>): KeyTree {
    const tree: KeyTree = new Map()
    for (const path of paths) {
        const parts = path.split('.')
        let current = tree
        for (let i = 0; i < parts.length; i++) {
            const existing = current.get(parts[i])
            if (current.has(parts[i]) && existing === null) {
                break
            }
            if (i === parts.length - 1) {
                current.set(parts[i], null)
            } else {
                let child = existing
                if (!child) {
                    child = new Map()
                    current.set(parts[i], child)
                }
                current = child
            }
        }
    }
    return tree
}

// The key "a.b" and the nested path {"a": {"b": ...}} name the same property, so both are matched.
function resolveKey(tree: KeyTree, key: string): { drop: boolean; child: KeyTree | null } {
    let keys = tree
    let rest = key
    for (;;) {
        const dot = rest.indexOf('.')
        const segment = dot === -1 ? rest : rest.slice(0, dot)
        if (!keys.has(segment)) {
            return { drop: false, child: null }
        }
        const child = keys.get(segment)!
        if (child === null) {
            return { drop: true, child: null }
        }
        if (dot === -1) {
            return { drop: false, child }
        }
        keys = child
        rest = rest.slice(dot + 1)
    }
}

function dropKeys(value: unknown, tree: KeyTree): { value: unknown; changed: boolean } {
    if (Array.isArray(value)) {
        let changed = false
        const items = value.map((item) => {
            const result = dropKeys(item, tree)
            changed ||= result.changed
            return result.value
        })
        return changed ? { value: items, changed } : { value, changed }
    }
    if (value === null || typeof value !== 'object') {
        return { value, changed: false }
    }
    let changed = false
    const result: Record<string, unknown> = {}
    for (const [key, child] of Object.entries(value)) {
        const { drop, child: childTree } = resolveKey(tree, key)
        if (drop) {
            changed = true
            continue
        }
        if (childTree) {
            const nested = dropKeys(child, childTree)
            changed ||= nested.changed
            result[key] = nested.value
        } else {
            result[key] = child
        }
    }
    return changed ? { value: result, changed } : { value, changed }
}

/** What to remove from the data one function receives. Built once per team and allow list. */
export type HiddenPropertiesStripSpec = {
    event: KeyTree
    person: KeyTree
    /** Keyed by group type index. A group property with no index is hidden for every group type. */
    groups: Map<number | null, KeyTree>
    featureFlags: Set<string>
}

const isAllowed = (property: HiddenProperty, allowed: AllowedHiddenProperty[]): boolean =>
    allowed.some(
        (entry) =>
            entry.name === property.name &&
            entry.type === PROPERTY_TYPES[property.type] &&
            (entry.group_type_index ?? null) === property.group_type_index
    )

/**
 * The hidden properties a function must not receive, or null when it receives all of them. A function
 * with no allow list predates the setting, and only people who can see every hidden property can edit it.
 */
export function buildHiddenPropertiesStripSpec(
    hiddenProperties: HiddenProperty[],
    allowed: AllowedHiddenProperty[] | null | undefined
): HiddenPropertiesStripSpec | null {
    if (!allowed || hiddenProperties.length === 0) {
        return null
    }
    const stripped = hiddenProperties.filter((property) => !isAllowed(property, allowed))
    if (stripped.length === 0) {
        return null
    }

    const eventPaths: string[] = []
    const personPaths: string[] = []
    const groupPaths = new Map<number | null, string[]>()
    const featureFlags = new Set<string>()

    for (const property of stripped) {
        switch (PROPERTY_TYPES[property.type]) {
            case 'event':
                eventPaths.push(property.name)
                if (property.name.startsWith(FEATURE_FLAG_PROPERTY_PREFIX)) {
                    featureFlags.add(property.name.slice(FEATURE_FLAG_PROPERTY_PREFIX.length))
                }
                break
            case 'person':
                personPaths.push(property.name)
                for (const container of PERSON_PROPERTY_CONTAINERS) {
                    eventPaths.push(`${container}.${property.name}`)
                }
                break
            case 'group': {
                const paths = groupPaths.get(property.group_type_index) ?? []
                paths.push(property.name)
                groupPaths.set(property.group_type_index, paths)
                break
            }
            case 'session':
                // Session properties are not part of the data a function receives.
                break
        }
    }

    return {
        event: buildKeyTree(eventPaths),
        person: buildKeyTree(personPaths),
        groups: new Map([...groupPaths].map(([index, paths]) => [index, buildKeyTree(paths)])),
        featureFlags,
    }
}

function stripObject<T>(value: T, tree: KeyTree | undefined): { value: T; changed: boolean } {
    if (!tree || tree.size === 0) {
        return { value, changed: false }
    }
    const result = dropKeys(value, tree)
    return { value: result.value as T, changed: result.changed }
}

function stripFeatureFlags(
    properties: Record<string, unknown>,
    flags: Set<string>
): { value: Record<string, unknown>; changed: boolean } {
    const featureFlags = properties['$feature_flags']
    if (flags.size === 0 || !featureFlags || typeof featureFlags !== 'object' || Array.isArray(featureFlags)) {
        return { value: properties, changed: false }
    }
    const remaining = Object.fromEntries(Object.entries(featureFlags).filter(([key]) => !flags.has(key)))
    if (Object.keys(remaining).length === Object.keys(featureFlags).length) {
        return { value: properties, changed: false }
    }
    return { value: { ...properties, $feature_flags: remaining }, changed: true }
}

/**
 * Removes the hidden properties from the data a function receives, the way queries hide them from a member
 * without access. Returns the same object when nothing was removed, so stripping twice changes nothing.
 */
export function stripHiddenProperties<T extends HogFunctionInvocationGlobals>(
    globals: T,
    spec: HiddenPropertiesStripSpec | null,
    team: Pick<Team, 'person_display_name_properties'>
): T {
    if (!spec) {
        return globals
    }

    let changed = false
    let result: T = globals

    if (globals.event?.properties) {
        const event = stripObject(globals.event.properties, spec.event)
        const flags = stripFeatureFlags(event.value, spec.featureFlags)
        if (event.changed || flags.changed) {
            result = { ...result, event: { ...globals.event, properties: flags.value } }
            changed = true
        }
    }

    if (globals.person?.properties) {
        const person = stripObject(globals.person.properties, spec.person)
        if (person.changed) {
            // The display name is one of the person's properties, such as their email.
            const distinctId = globals.person.distinct_id ?? globals.event?.distinct_id ?? globals.person.id
            result = {
                ...result,
                person: {
                    ...globals.person,
                    properties: person.value,
                    name: getPersonDisplayName(team as Team, distinctId, person.value),
                },
            }
            changed = true
        }
    }

    // `$groupidentify` events carry the group's properties in `$group_set`. Every group rule applies, whatever the
    // group type: a stored job no longer carries the loaded groups, so matching on the type would strip a job
    // differently when it runs than when it was queued.
    const groupSet = result.event?.properties?.['$group_set']
    if (groupSet && typeof groupSet === 'object' && !Array.isArray(groupSet) && spec.groups.size > 0) {
        let properties = groupSet as Record<string, unknown>
        for (const tree of spec.groups.values()) {
            properties = stripObject(properties, tree).value
        }
        if (properties !== groupSet) {
            result = {
                ...result,
                event: { ...result.event, properties: { ...result.event.properties, $group_set: properties } },
            }
            changed = true
        }
    }

    if (globals.groups) {
        let groupsChanged = false
        const groups = Object.fromEntries(
            Object.entries(globals.groups).map(([key, group]) => {
                if (!group?.properties) {
                    return [key, group]
                }
                let properties = group.properties
                for (const index of [group.index, null]) {
                    const stripped = stripObject(properties, spec.groups.get(index))
                    properties = stripped.value
                    groupsChanged ||= stripped.changed
                }
                return [key, properties === group.properties ? group : { ...group, properties }]
            })
        )
        if (groupsChanged) {
            result = { ...result, groups }
            changed = true
        }
    }

    return changed ? result : globals
}

/** Builds strip specs for many functions of one team, sharing them between functions with the same allow list. */
export class HiddenPropertiesStripper {
    private specs = new Map<string, HiddenPropertiesStripSpec | null>()

    constructor(
        private hiddenProperties: HiddenProperty[],
        private team: Pick<Team, 'person_display_name_properties'>
    ) {}

    public specFor(hogFunction: Pick<HogFunctionType, 'allowed_hidden_properties'>): HiddenPropertiesStripSpec | null {
        const allowed = hogFunction.allowed_hidden_properties
        if (!allowed || this.hiddenProperties.length === 0) {
            return null
        }
        const key = JSON.stringify(allowed)
        if (!this.specs.has(key)) {
            this.specs.set(key, buildHiddenPropertiesStripSpec(this.hiddenProperties, allowed))
        }
        return this.specs.get(key)!
    }

    public strip<T extends HogFunctionInvocationGlobals>(
        globals: T,
        hogFunction: Pick<HogFunctionType, 'allowed_hidden_properties'>
    ): T {
        return stripHiddenProperties(globals, this.specFor(hogFunction), this.team)
    }
}
