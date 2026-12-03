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

export const OFF_KILL_SWITCH_NOTE =
    'This flag is off, and its `disable-` key makes it a kill switch: turning it on hides the feature. Leave it off, ' +
    'and do not recommend turning it on. Tell the user it stays off until they need to hide the feature.'

export const NO_AUDIENCE_NOTE =
    'This flag is on, but it serves nobody yet: no release condition rolls out to anyone. Tell the user, and offer ' +
    'to set the rollout they want with `update-feature-flag`.'

export const PARTIAL_ROLLOUT_NOTE =
    'This flag is on for part of its audience as soon as its code ships. Offer a rollout plan, with when to widen it ' +
    'and what to check first, and offer to schedule the next change with `scheduled-changes-create`.'

export const FULL_ROLLOUT_NOTE =
    'This flag is on and serves everyone its conditions match as soon as its code ships. Tell the user who that is.'

export const SCHEDULE_TIME_ZONE_NOTE =
    " A scheduled change runs in the project's time zone. When the user gives a time without a zone, use the zone " +
    'from `project-get`, not UTC.'

export const OFF_CHECK_NOTE =
    ' `feature-flags-test-evaluation-create` cannot see a flag that is off. Check who this flag will reach with ' +
    '`feature-flags-user-blast-radius-create` on each release condition, and multiply `affected` by that ' +
    "condition's rollout percentage. Use test evaluation once the user turns the flag on."

export const CLIENT_CHECK_NOTE =
    ' `feature-flags-test-evaluation-create` cannot see a flag that evaluates only on the client. Check who this ' +
    'flag reaches with `feature-flags-user-blast-radius-create` on each release condition, and multiply ' +
    "`affected` by that condition's rollout percentage."

export const ON_CHECK_NOTE =
    ' Check who gets the flag with `feature-flags-test-evaluation-create`, not the live /flags API.'

export const NEXT_STEP_TAIL =
    ' End your reply with one question for the user about the next step. For the full flow, load the ' +
    '`posthog:creating-feature-flags` skill.'

export const BATCH_SIZE = 5
export const BATCH_WINDOW_MINUTES = 10
export const BATCH_WINDOW_MS = BATCH_WINDOW_MINUTES * 60 * 1000
export const BATCH_CHECK_TIMEOUT_MS = 2000

export const BATCH_NOTE =
    `The user has created ${BATCH_SIZE} flags in the last ${BATCH_WINDOW_MINUTES} minutes. Before you create more, ` +
    'confirm the plan with the user: which of these flags the code will check now, and which can wait. To copy ' +
    'flags into another PostHog project, use `feature-flags-copy-flags-create` instead of creating them one by one. ' +
    'When the flags come from another flag tool, plan the switch of the code along with the flags, because a ' +
    'migrated flag launches only when the code moves over.'

async function isNewBatch(context: Context, creatorId: number): Promise<boolean> {
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), BATCH_CHECK_TIMEOUT_MS)
    try {
        const projectId = await context.stateManager.getProjectId()
        const page = await context.api.request<Schemas.PaginatedFeatureFlagList>({
            method: 'GET',
            path: `/api/projects/${encodeURIComponent(String(projectId))}/feature_flags/`,
            query: { created_by_id: creatorId, order: '-created_at', limit: BATCH_SIZE + 1 },
            signal: controller.signal,
        })
        const now = Date.now()
        const inWindow = page.results.filter((flag) => now - Date.parse(flag.created_at) <= BATCH_WINDOW_MS)
        return inWindow.length === BATCH_SIZE
    } catch {
        return false
    } finally {
        clearTimeout(timer)
    }
}

function rolloutPercentages(flag: Record<string, unknown>): number[] {
    const filters = isRecord(flag.filters) ? flag.filters : {}
    const groups = Array.isArray(filters.groups) ? filters.groups : []
    return groups.map((group) =>
        isRecord(group) && typeof group.rollout_percentage === 'number' ? group.rollout_percentage : 100
    )
}

function stateNote(flag: Record<string, unknown>): string {
    if (flag.active === false) {
        return typeof flag.key === 'string' && flag.key.startsWith('disable-')
            ? OFF_KILL_SWITCH_NOTE
            : OFF_FLAG_NOTE + SCHEDULE_TIME_ZONE_NOTE
    }
    const rollouts = rolloutPercentages(flag)
    if (rollouts.every((rollout) => rollout <= 0)) {
        return NO_AUDIENCE_NOTE
    }
    return rollouts.some((rollout) => rollout > 0 && rollout < 100)
        ? PARTIAL_ROLLOUT_NOTE + SCHEDULE_TIME_ZONE_NOTE
        : FULL_ROLLOUT_NOTE
}

function checkNote(flag: Record<string, unknown>): string {
    if (flag.evaluation_runtime === 'client') {
        return CLIENT_CHECK_NOTE
    }
    return flag.active === false ? OFF_CHECK_NOTE : ON_CHECK_NOTE
}

export function nextStepNote(flag: Record<string, unknown>): string {
    return stateNote(flag) + checkNote(flag) + NEXT_STEP_TAIL
}

async function withReleaseSuggestions(
    context: Context,
    flag: Record<string, unknown>,
    flagId: number
): Promise<Record<string, unknown>> {
    const releases = await fetchFlagReleases(context, flagId).catch(() => null)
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
        withReleaseSuggestions(context, flag, flag.id),
        isLaunchFlagOn(context),
    ])
    if (!launchFlagOn) {
        return withReleases
    }
    const note = nextStepNote(flag)
    const creatorId = isRecord(flag.created_by) ? flag.created_by.id : undefined
    const batch = typeof creatorId === 'number' && (await isNewBatch(context, creatorId))
    return withAgentNote(withReleases, batch ? `${BATCH_NOTE} ${note}` : note)
}

export default { afterResponse } satisfies ToolHooks<unknown>
