import {
    getPlayerFrameScale,
    isIOS,
    PlayerFrameDimensions,
    PlayerFrameScale,
} from 'scenes/session-recordings/player/playerFrameScaling'

const IPHONE =
    'Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1'
const MAC_SAFARI =
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.6 Safari/605.1.15'
const ANDROID_CHROME =
    'Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36'

describe('isIOS', () => {
    const original = { userAgent: navigator.userAgent, maxTouchPoints: navigator.maxTouchPoints }

    function setNavigator(userAgent: string, maxTouchPoints: number): void {
        Object.defineProperty(window.navigator, 'userAgent', { value: userAgent, configurable: true })
        Object.defineProperty(window.navigator, 'maxTouchPoints', { value: maxTouchPoints, configurable: true })
    }

    afterEach(() => {
        setNavigator(original.userAgent, original.maxTouchPoints)
    })

    it.each([
        ['iPhone Safari', IPHONE, 5, true],
        ['iPad reporting a Macintosh user agent', MAC_SAFARI, 5, true],
        ['macOS Safari', MAC_SAFARI, 0, false],
        ['Android Chrome', ANDROID_CHROME, 5, false],
    ] as [string, string, number, boolean][])('%s', (_, userAgent, maxTouchPoints, expected) => {
        setNavigator(userAgent, maxTouchPoints)

        expect(isIOS()).toBe(expected)
    })
})

describe('getPlayerFrameScale', () => {
    it.each([
        [
            'shrinks a desktop capture with transform',
            { width: 855, height: 500 },
            { width: 1710, height: 881 },
            { scale: 0.5, transform: 'scale(0.5)' },
            undefined,
        ],
        [
            'drops the transform when the recording fits exactly, so Chrome does not paint outside the clip',
            { width: 1710, height: 881 },
            { width: 1710, height: 881 },
            { scale: 1, transform: null },
            undefined,
        ],
        [
            'picks the height ratio when that axis is the tighter fit',
            { width: 1710, height: 440 },
            { width: 1710, height: 880 },
            { scale: 0.5, transform: 'scale(0.5)' },
            undefined,
        ],
        [
            'grows a recording smaller than the player to fill it',
            { width: 1500, height: 900 },
            { width: 1000, height: 500 },
            { scale: 1.5, transform: 'scale(1.5)' },
            undefined,
        ],
        [
            'stops growing at the default cap, so a phone screenshot does not blur',
            { width: 1600, height: 1800 },
            { width: 390, height: 844 },
            { scale: 2, transform: 'scale(2)' },
            undefined,
        ],
        [
            'leaves a recording that reports no size unscaled, instead of dividing by zero',
            { width: 1920, height: 1080 },
            { width: 0, height: 0 },
            { scale: 1, transform: null },
            undefined,
        ],
        [
            'respects a lower cap, which exports use to render at the recorded size',
            { width: 1920, height: 1080 },
            { width: 1000, height: 500 },
            { scale: 1, transform: null },
            1,
        ],
    ] as [string, PlayerFrameDimensions, PlayerFrameDimensions, PlayerFrameScale, number | undefined][])(
        '%s',
        (_, parent, recorded, expected, maxScale) => {
            expect(getPlayerFrameScale(parent, recorded, maxScale)).toEqual(expected)
        }
    )
})
