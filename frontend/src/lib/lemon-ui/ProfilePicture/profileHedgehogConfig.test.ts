import { profileHedgehogConfig } from './profileHedgehogConfig'

describe('profileHedgehogConfig', () => {
    test.each([
        ['a valid minimal config', { use_as_profile: true, skin: 'robohog', color: 'red', accessories: ['cap'] }, true],
        [
            'a valid version 2 config',
            { use_as_profile: true, actor_options: { id: 'x', skin: 'default', accessories: ['cap'] } },
            true,
        ],
        [
            'a coloured accessory',
            { use_as_profile: true, accessories: ['sunglasses', { id: 'beret', color: 'red' }] },
            true,
        ],
        ['an accessory object without an id', { use_as_profile: true, accessories: [{ color: 'red' }] }, false],
        [
            'an accessory with a colour that is not a string',
            { use_as_profile: true, accessories: [{ id: 'beret', color: 7 }] },
            false,
        ],
        ['a config not used as the picture', { use_as_profile: false, accessories: ['cap'] }, false],
        ['accessories that are not a list', { use_as_profile: true, accessories: 'cap' }, false],
        ['too many accessories', { use_as_profile: true, accessories: Array(33).fill('cap') }, false],
        ['a skin that is not a string', { use_as_profile: true, skin: 7 }, false],
        ['version 2 options that are not an object', { use_as_profile: true, actor_options: 'broken' }, false],
    ])('returns a config only for %s', (_case, hedgehog_config, expected) => {
        expect(!!profileHedgehogConfig({ email: 'a@example.com', hedgehog_config })).toBe(expected)
    })
})
