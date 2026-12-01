import { FEATURE_FLAGS, FeatureFlagKey } from 'lib/constants'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'

import type { ProductBriefListApi } from 'products/pulse/frontend/generated/api.schemas'

// pinned: stored in each person's hidden sources and sent as `source` on `today for you source toggled`.
export type TodayForYouSource = 'reports' | 'monitoring' | 'pulse' | 'highlights'

export interface TodayForYouSourceSpec {
    source: TodayForYouSource
    label: string
    flag?: FeatureFlagKey
}

export const TODAY_FOR_YOU_SOURCES: readonly TodayForYouSourceSpec[] = [
    { source: 'reports', label: 'Self-driving reports' },
    { source: 'monitoring', label: 'Fixes being monitored', flag: FEATURE_FLAGS.SIGNALS_REPORT_MONITORING },
    { source: 'pulse', label: 'Pulse briefs', flag: FEATURE_FLAGS.PULSE },
    { source: 'highlights', label: 'Highlights' },
]

export function availableForYouSources(featureFlags: FeatureFlagsSet): TodayForYouSourceSpec[] {
    return TODAY_FOR_YOU_SOURCES.filter((spec) => !spec.flag || !!featureFlags[spec.flag])
}

export interface TodayPulseBrief {
    brief: ProductBriefListApi
    configName: string | null
}
