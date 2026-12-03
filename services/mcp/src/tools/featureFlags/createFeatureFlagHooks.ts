import type { Schemas } from '@/api/generated'
import { isRecord } from '@/lib/plain-object'
import type { ToolHooks } from '@/tools/tool-hooks'
import { withAgentNote } from '@/tools/tool-utils'
import type { Context } from '@/tools/types'

import { withConditionIds } from './conditionIds'
import { isLaunchFlagOn } from './launchFlag'

export const RELEASE_SUGGESTIONS_TIMEOUT_MS = 2000

export const RELEASE_SUGGESTIONS_NOTE =
    'This project groups feature flags into releases, and these existing releases look related to this flag. Ask the ' +
    'user whether to add the flag to one of them; do not add it without asking. To add it, read the release with ' +
    '`release-get`, then call `release-update` with its `feature_flag_ids` plus this flag.'

export const AUTO_RELEASE_NOTE =
    ' In about a minute PostHog puts this flag in a release of its own, unless it is already in one. If that has ' +
    'happened by the time the user answers, merge that release into the chosen one with `release-merge` instead.'

async function fetchFlagReleases(context: Context, flagId: number): Promise<Schemas.FlagReleases> {
    const projectId = await context.stateManager.getProjectId()
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), RELEASE_SUGGESTIONS_TIMEOUT_MS)
    try {
        return await context.api.request<Schemas.FlagReleases>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/releases/flag_suggestions/`,
            query: { feature_flag_id: flagId },
            signal: controller.signal,
        })
    } finally {
        clearTimeout(timer)
    }
}

export const OFF_FLAG_NOTE =
    'This flag is off, so it serves nobody yet, whatever its rollout. Tell the user, and recommend turning it on as ' +
    'the next step: now, once its code is live, or at a set time with `scheduled-changes-create`. Turn it on or ' +
    'schedule it only after the user confirms.'

export const PARTIAL_ROLLOUT_NOTE =
    'This flag is on for part of its audience as soon as its code ships. Offer a rollout plan, with when to widen it ' +
    'and what to check first, and offer to schedule the next change with `scheduled-changes-create`.'

export const FULL_ROLLOUT_NOTE =
    'This flag is on and serves everyone its conditions match as soon as its code ships. Tell the user who that is.'

export const NEXT_STEP_TAIL =
    ' Check the flag with `feature-flags-test-evaluation-create`, not the live /flags API. End your reply with one ' +
    'question for the user about the next step. For the full flow, load the creating-feature-flags skill.'

function rolloutPercentages(flag: Record<string, unknown>): number[] {
    const filters = isRecord(flag.filters) ? flag.filters : {}
    const groups = Array.isArray(filters.groups) ? filters.groups : []
    return groups.map((group) =>
        isRecord(group) && typeof group.rollout_percentage === 'number' ? group.rollout_percentage : 100
    )
}

export function nextStepNote(flag: Record<string, unknown>): string {
    if (flag.active === false) {
        return OFF_FLAG_NOTE + NEXT_STEP_TAIL
    }
    const partial = rolloutPercentages(flag).some((rollout) => rollout > 0 && rollout < 100)
    return (partial ? PARTIAL_ROLLOUT_NOTE : FULL_ROLLOUT_NOTE) + NEXT_STEP_TAIL
}

async function withReleaseSuggestions(
    context: Context,
    flag: Record<string, unknown> & { id: number }
): Promise<Record<string, unknown>> {
    const releases = await fetchFlagReleases(context, flag.id).catch(() => null)
    if (!releases || releases.current.length > 0 || releases.suggestions.length === 0) {
        return flag
    }
    return {
        ...flag,
        release_suggestions: releases.suggestions,
        release_suggestions_note: releases.auto_release
            ? RELEASE_SUGGESTIONS_NOTE + AUTO_RELEASE_NOTE
            : RELEASE_SUGGESTIONS_NOTE,
    }
}

async function afterResponse(context: Context, _params: unknown, result: unknown): Promise<unknown> {
    const flag = withConditionIds(result)
    if (!isRecord(flag) || typeof flag.id !== 'number') {
        return flag
    }
    const [withReleases, launchFlagOn] = await Promise.all([
        withReleaseSuggestions(context, flag as Record<string, unknown> & { id: number }),
        isLaunchFlagOn(context),
    ])
    return launchFlagOn ? withAgentNote(withReleases, nextStepNote(flag)) : withReleases
}

export default { afterResponse } satisfies ToolHooks<unknown>
