import { MakeLogicType, kea, key, path, props, selectors } from 'kea'

import { urls } from 'scenes/urls'

import type { Breadcrumb } from '~/types'

import { VISION_ROOT_BREADCRUMB } from '../utils/breadcrumbs'

export type VisionPage = 'search' | 'usage'

const PAGES: Record<VisionPage, { name: string; path: () => string }> = {
    search: { name: 'Search', path: urls.replayVisionSearch },
    usage: { name: 'Usage', path: urls.replayVisionUsage },
}

export interface VisionPageSceneLogicProps {
    page: VisionPage
}

export type visionPageSceneLogicType = MakeLogicType<
    { breadcrumbs: Breadcrumb[] },
    Record<string, never>,
    VisionPageSceneLogicProps
>

/** Breadcrumbs for the Replay vision pages that need no state of their own. */
export const visionPageSceneLogic = kea<visionPageSceneLogicType>([
    props({} as VisionPageSceneLogicProps),
    key(({ page }) => page),
    path((page) => ['products', 'replay_vision', 'frontend', 'replay_scanners', 'visionPageSceneLogic', page]),

    selectors(({ props }) => ({
        breadcrumbs: [
            () => [],
            (): Breadcrumb[] => [
                VISION_ROOT_BREADCRUMB,
                { key: `replay-vision-${props.page}`, name: PAGES[props.page].name, path: PAGES[props.page].path() },
            ],
        ],
    })),
])
