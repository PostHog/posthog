import {
    EventPropertyFilter,
    FilterLogicalOperator,
    PropertyFilterType,
    PropertyOperator,
    UniversalFiltersGroup,
} from '~/types'

import type { ReplayScanner } from '../types'
import { groupHasNoFilters, showsLegacyTargetingCard } from './ScannerTriggers'

const leaf: EventPropertyFilter = {
    type: PropertyFilterType.Event,
    key: '$current_url',
    operator: PropertyOperator.IContains,
    value: 'checkout',
}

function group(...values: UniversalFiltersGroup['values']): UniversalFiltersGroup {
    return { type: FilterLogicalOperator.And, values }
}

describe('groupHasNoFilters', () => {
    it.each([
        // The shape recordingsQueryToUniversalFilters produces for a scanner with no filters: an outer group
        // wrapping one empty inner group, so a length check on the outer group would wrongly report a filter.
        ['outer group wrapping an empty inner group', group(group()), true],
        ['a group with no values at all', group(), true],
        ['empty groups nested several levels deep', group(group(group(group()))), true],
        ['outer group wrapping an inner group with a leaf', group(group(leaf)), false],
        ['a leaf directly on the outer group', group(leaf), false],
        ['one empty group alongside one holding a leaf', group(group(), group(leaf)), false],
    ])('%s', (_name, value, expected) => {
        expect(groupHasNoFilters(value as UniversalFiltersGroup)).toBe(expected)
    })
})

describe('showsLegacyTargetingCard', () => {
    const scanner = (fields: Record<string, any>): ReplayScanner =>
        ({ scanner_type: 'monitor', scanner_config: { prompt: 'p' }, ...fields }) as ReplayScanner

    const mirrored = { kind: 'experiment', experiment_id: 7, variants: ['control'] }

    it.each([
        // save() mirrors a scope onto every legacy-targeted row, so hiding on the scope alone
        // leaves the scanner with neither this card nor the flag-gated scope field.
        [
            'a mirrored scope with the flag off, which this card still edits',
            { scope: mirrored, experiment_targeting: { experiment_id: 7, variant: 'control' } },
            false,
            true,
        ],
        [
            'a mirrored scope with the flag on, which the scope field owns',
            { scope: mirrored, experiment_targeting: { experiment_id: 7, variant: 'control' } },
            true,
            false,
        ],
        // The API refuses removing a stored scope, so the card's button could not do what it offers.
        ['a scope-only scanner with the flag off', { scope: mirrored }, false, false],
        ['a scope-only scanner with the flag on', { scope: mirrored }, true, false],
        ['no scope with the flag on', {}, true, true],
        [
            'the retired experiment type, which shows its experiment in the filters card',
            { scanner_type: 'experiment' },
            true,
            false,
        ],
    ])('%s', (_name, fields, scannerScope, expected) => {
        expect(showsLegacyTargetingCard(scanner(fields as Record<string, any>), scannerScope as boolean)).toBe(expected)
    })
})
