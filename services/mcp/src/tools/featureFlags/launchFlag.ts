import { buildMCPAnalyticsGroups } from '@/lib/posthog/analytics'
import { isFeatureFlagEnabled, resolveFeatureFlagOverrides } from '@/lib/posthog/flags'
import type { Context } from '@/tools/types'

export const FEATURE_FLAGS_LAUNCH_FLAG = 'feature-flags-mcp-launch'

export async function isLaunchFlagOn(context: Context): Promise<boolean> {
    const override = resolveFeatureFlagOverrides()[FEATURE_FLAGS_LAUNCH_FLAG]
    if (override !== undefined) {
        return override === true
    }
    try {
        const analyticsContext = await context.stateManager.getAnalyticsContext().catch(() => undefined)
        return await isFeatureFlagEnabled(
            FEATURE_FLAGS_LAUNCH_FLAG,
            await context.getDistinctId(),
            analyticsContext ? buildMCPAnalyticsGroups(analyticsContext) : undefined
        )
    } catch {
        return false
    }
}
