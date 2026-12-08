import { platformSupportSummary } from './platformSupportDetails'
import { PlatformSupport } from './types'

describe('platformSupportSummary', () => {
    test.each<[string, PlatformSupport | undefined, string, boolean, boolean]>([
        ['native only', { version: '1.0.0' }, 'supported', true, true],
        [
            'native and hybrids all supported',
            { version: '1.0.0', hybridSdks: { flutter: { version: '2.0.0' } } },
            'supported',
            true,
            true,
        ],
        [
            'native supported, hybrid unsupported',
            { version: '1.0.0', hybridSdks: { reactNative: false } },
            'caveat',
            true,
            true,
        ],
        ['hybrid only', { hybridSdks: { kmp: { version: '1.2.0' } } }, 'caveat', true, true],
        ['native with note', { version: '1.0.0', note: 'caveat' }, 'caveat', true, true],
        ['note without version', { note: 'via code config' }, 'caveat', false, true],
        ['empty version', { version: '' }, 'unsupported', false, false],
        ['all unsupported', { hybridSdks: { flutter: false, reactNative: false } }, 'unsupported', false, true],
        ['false', false, 'unsupported', false, false],
        ['undefined', undefined, 'unsupported', false, false],
    ])('%s', (_name, platform, status, hasSupportedSdk, hasDetails) => {
        expect(platformSupportSummary(platform)).toMatchObject({ status, hasSupportedSdk, hasDetails })
    })

    it('lists hybrid SDKs in config order with labels', () => {
        const { hybridSdks } = platformSupportSummary({
            version: '1.0.0',
            hybridSdks: { kmp: { version: '1.0.0' }, reactNative: { version: '2.0.0' } },
        })
        expect(hybridSdks.map(({ key, label }) => [key, label])).toEqual([
            ['kmp', 'KMP'],
            ['reactNative', 'React Native'],
        ])
    })
})
