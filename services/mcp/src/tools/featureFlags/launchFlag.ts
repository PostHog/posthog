import { buildMCPAnalyticsGroups } from '@/lib/posthog/analytics'
import { evaluateFeatureFlags, resolveFeatureFlagOverrides } from '@/lib/posthog/flags'
import type { Context } from '@/tools/types'

export const FEATURE_FLAGS_LAUNCH_FLAG = 'feature-flags-mcp-launch'

export const LAUNCH_FLAG_TIMEOUT_MS = 2000

async function evaluateLaunchFlag(context: Context): Promise<boolean> {
    try {
        const analyticsContext = await context.stateManager.getAnalyticsContext().catch(() => undefined)
        const { flags } = await evaluateFeatureFlags(
            [FEATURE_FLAGS_LAUNCH_FLAG],
            await context.getDistinctId(),
            analyticsContext ? buildMCPAnalyticsGroups(analyticsContext) : undefined
        )
        return flags[FEATURE_FLAGS_LAUNCH_FLAG] === true
    } catch {
        return false
    }
}

export async function isLaunchFlagOn(context: Context): Promise<boolean> {
    const override = resolveFeatureFlagOverrides()[FEATURE_FLAGS_LAUNCH_FLAG]
    if (override !== undefined) {
        return override === true
    }
    let timer: ReturnType<typeof setTimeout> | undefined
    const deadline = new Promise<boolean>((resolve) => {
        timer = setTimeout(() => resolve(false), LAUNCH_FLAG_TIMEOUT_MS)
    })
    try {
        return await Promise.race([evaluateLaunchFlag(context), deadline])
    } finally {
        clearTimeout(timer)
    }
}
