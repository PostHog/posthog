import type {
    HogFunctionAllowedHiddenPropertyApi,
    HogFunctionHiddenPropertiesApi,
} from 'products/cdp/frontend/generated/api.schemas'

import { allowedHiddenPropertiesForCopy, hiddenPropertiesSaveDisabledReason } from './hiddenPropertiesUtils'

const email: HogFunctionAllowedHiddenPropertyApi = { name: 'email', type: 'person', group_type_index: null }
const plan: HogFunctionAllowedHiddenPropertyApi = { name: 'plan', type: 'person', group_type_index: null }
const emailEvent: HogFunctionAllowedHiddenPropertyApi = { name: 'email', type: 'event', group_type_index: null }

const info = (hiddenFromYou: HogFunctionAllowedHiddenPropertyApi[], canUse = true): HogFunctionHiddenPropertiesApi => ({
    hidden_properties: [email, plan],
    hidden_from_you: hiddenFromYou,
    can_use_destinations: canUse,
})

const RECEIVES = 'This destination receives properties hidden from you'
const BLOCKED = "Some properties are hidden from you, so you can't use this"

describe('hidden properties', () => {
    test.each([
        ['a member who sees everything, every property', 'destination', null, false, info([]), undefined],
        ['a new destination with no choice gets the default', 'destination', undefined, true, info([email]), undefined],
        ['a new destination sent as null gets the default', 'destination', null, true, info([email]), undefined],
        ['an existing destination receiving every property', 'destination', null, false, info([email]), RECEIVES],
        ['an allow list with a property hidden from you', 'destination', [plan, email], false, info([email]), RECEIVES],
        ['an allow list of visible properties', 'destination', [plan], false, info([email]), undefined],
        ['the same name with another type', 'internal_destination', [emailEvent], false, info([email]), undefined],
        ['a type the workers do not strip for', 'transformation', [], false, info([email]), BLOCKED],
        ['the feature turned off', 'destination', [], false, info([email], false), BLOCKED],
    ] as const)('save: %s', (_name, type, value, isNew, hiddenInfo, expected) => {
        expect(
            hiddenPropertiesSaveDisabledReason(
                type,
                value as HogFunctionAllowedHiddenPropertyApi[] | null | undefined,
                isNew,
                hiddenInfo
            )
        ).toEqual(expected)
    })

    test.each([
        ['still loading', true, 'Loading your property access'],
        ['the request failed, so the API decides', false, undefined],
    ])('save before your property access is known: %s', (_name, loading, expected) => {
        expect(hiddenPropertiesSaveDisabledReason('destination', [], true, null, loading)).toEqual(expected)
    })

    test.each([
        ['a member who sees everything keeps the copy as is', null, [], null],
        ['a copy of one that receives everything starts from your default', null, [email], undefined],
        ['properties hidden from you are left out', [plan, email], [email], [plan]],
    ] as const)('copying a destination: %s', (_name, value, hiddenFromYou, expected) => {
        expect(
            allowedHiddenPropertiesForCopy(
                value as HogFunctionAllowedHiddenPropertyApi[] | null,
                hiddenFromYou as unknown as HogFunctionAllowedHiddenPropertyApi[]
            )
        ).toEqual(expected)
    })
})
