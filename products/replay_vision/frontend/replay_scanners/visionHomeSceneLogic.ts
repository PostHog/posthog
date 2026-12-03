import { MakeLogicType, kea, path } from 'kea'
import { router, urlToAction } from 'kea-router'

import { addProductIntent } from 'lib/utils/product-intents'
import { urls } from 'scenes/urls'

import { ProductIntentContext, ProductKey } from '~/queries/schema/schema-general'

// Matches LLM Analytics' dashboard dwell gate, so the shallow-intent bar is the same across products.
export const REPLAY_VISION_INTENT_DWELL_MS = 15000

// Pinned: the home used to hold these as `?tab=` views, and bookmarks and docs still link them. Any other tab,
// such as the old scanner list, lands on the home.
const LEGACY_TAB_URLS: Partial<Record<string, () => string>> = {
    search: urls.replayVisionSearch,
    usage: urls.replayVisionUsage,
}

export type visionHomeSceneLogicType = MakeLogicType<Record<string, never>, Record<string, never>>

export const visionHomeSceneLogic = kea<visionHomeSceneLogicType>([
    path(['products', 'replay_vision', 'frontend', 'replay_scanners', 'visionHomeSceneLogic']),

    urlToAction(({ cache }) => ({
        [urls.replayVision()]: (_, searchParams) => {
            const { tab, ...rest } = searchParams
            if (typeof tab === 'string') {
                const target = Object.hasOwn(LEGACY_TAB_URLS, tab) ? LEGACY_TAB_URLS[tab] : undefined
                // The old scanner list's filters mean nothing on the home, so only a tab with its own page keeps them.
                router.actions.replace(
                    target ? target() : urls.replayVision(),
                    target ? rest : {},
                    router.values.hashParams
                )
                return
            }
            // Shallow product intent: reading the home for a while is interest, and it's the only signal
            // the people who never create a scanner ever produce. Gated on dwell rather than on the route
            // firing, because a bounce would otherwise start the team's 30-day activation clock. A
            // disposable, so the clock pauses while the tab is hidden: a background tab is not dwell.
            if (!cache.dwellIntentArmed) {
                cache.dwellIntentArmed = true
                cache.disposables.add(() => {
                    const timer = setTimeout(() => {
                        // Dropped once fired, so a later hide/show cycle does not register again.
                        cache.disposables.dispose('replayVisionDwell')
                        void addProductIntent({
                            product_type: ProductKey.REPLAY_VISION,
                            intent_context: ProductIntentContext.REPLAY_VISION_VIEWED,
                        })
                    }, REPLAY_VISION_INTENT_DWELL_MS)
                    return () => clearTimeout(timer)
                }, 'replayVisionDwell')
            }
        },
    })),
])
