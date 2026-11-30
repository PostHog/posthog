import { FEATURE_FLAGS, FeatureFlagKey } from 'lib/constants'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'

import type { ProductBriefListApi } from 'products/pulse/frontend/generated/api.schemas'

// pinned: stored in each person's hidden sources and sent as `source` on `today for you source toggled`.
export type TodayForYouSource = 'reports' | 'monitoring' | 'pulse' | 'highlights'

interface TodayForYouSourceSpec {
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

/**
 * The sources the list shows: every available one the person has not hidden. The person stores what they hid, not
 * what they show, so a source that becomes available later starts on.
 */
export function shownForYouSources(
    available: readonly TodayForYouSourceSpec[],
    hidden: readonly TodayForYouSource[]
): TodayForYouSource[] {
    return available.map((spec) => spec.source).filter((source) => !hidden.includes(source))
}

export interface TodayPulseBrief {
    brief: ProductBriefListApi
    configName: string | null
}
