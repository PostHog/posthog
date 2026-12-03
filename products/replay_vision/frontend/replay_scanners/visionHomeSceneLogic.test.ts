import { router } from 'kea-router'

import { removeProjectIdIfPresent } from 'lib/utils/kea-router'
import { addProductIntent } from 'lib/utils/product-intents'
import { urls } from 'scenes/urls'

import { ProductIntentContext, ProductKey } from '~/queries/schema/schema-general'
import { initKeaTests } from '~/test/init'

import { REPLAY_VISION_INTENT_DWELL_MS, visionHomeSceneLogic } from './visionHomeSceneLogic'

jest.mock('lib/utils/product-intents', () => ({
    addProductIntent: jest.fn().mockResolvedValue(null),
}))

describe('visionHomeSceneLogic', () => {
    let logic: ReturnType<typeof visionHomeSceneLogic.build>

    beforeEach(() => {
        initKeaTests()
        jest.useFakeTimers()
        ;(addProductIntent as jest.Mock).mockClear()
        logic = visionHomeSceneLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
        jest.useRealTimers()
    })

    test.each([
        ['scanners', { tab: 'scanners', search: 'checkout' }, '/replay-vision'],
        ['search', { tab: 'search', q: 'refund' }, '/replay-vision/search?q=refund'],
        ['usage', { tab: 'usage' }, '/replay-vision/usage'],
        ['highlights', { tab: 'highlights' }, '/replay-vision'],
    ])('sends an old ?tab=%s link to its page', (_, params, expected) => {
        router.actions.push(urls.replayVision(), params)

        const { pathname, search } = router.values.location
        expect(`${removeProjectIdIfPresent(pathname)}${search}`).toBe(expected)
    })

    // The dwell gate is the whole point of this signal: there is one ProductIntent row per team and its
    // created_at starts the 30-day activation clock, so a mount-and-bounce must not register.
    describe('shallow product intent', () => {
        it('does not register on mount alone', () => {
            router.actions.push(urls.replayVision())
            jest.advanceTimersByTime(REPLAY_VISION_INTENT_DWELL_MS - 1)

            expect(addProductIntent).not.toHaveBeenCalled()
        })

        it('registers once the dwell threshold passes', () => {
            router.actions.push(urls.replayVision())
            jest.advanceTimersByTime(REPLAY_VISION_INTENT_DWELL_MS)

            expect(addProductIntent).toHaveBeenCalledTimes(1)
            expect(addProductIntent).toHaveBeenCalledWith({
                product_type: ProductKey.REPLAY_VISION,
                intent_context: ProductIntentContext.REPLAY_VISION_VIEWED,
            })
        })

        it('registers once, not once per visit to the home', () => {
            router.actions.push(urls.replayVision())
            router.actions.push(urls.replayVisionUsage())
            router.actions.push(urls.replayVision())
            jest.advanceTimersByTime(REPLAY_VISION_INTENT_DWELL_MS * 3)

            expect(addProductIntent).toHaveBeenCalledTimes(1)
        })

        it('does not register after unmount', () => {
            router.actions.push(urls.replayVision())
            logic.unmount()
            jest.advanceTimersByTime(REPLAY_VISION_INTENT_DWELL_MS * 2)

            expect(addProductIntent).not.toHaveBeenCalled()
            logic.mount()
        })
    })
})
