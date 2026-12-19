import { findRecoverableApiError, PostHogApiError } from '@/lib/errors'

import { SKILL_READ_TOOLS } from './analytics'

/** `type` values the store stamps on the 404s the read tools get, from
 *  `products/skills/backend/api/`. A read 404 without one of them came from somewhere
 *  else, such as a route or a project the connection cannot reach. */
const FILE_MISSING_TYPE = 'skill_file_not_found'
const VERSION_MISSING_TYPE = 'skill_version_not_found'
const NAME_MISSING_TYPE = 'skill_not_found'
const SKILL_MISS_TYPES: ReadonlySet<string> = new Set([FILE_MISSING_TYPE, VERSION_MISSING_TYPE, NAME_MISSING_TYPE])

/** A self-hosted PostHog from before the file `type` sends only these details. */
const LEGACY_FILE_MISSING_DETAIL = 'not found in skill'
const LEGACY_SKILL_MISSING_DETAIL = 'Skill with name'

/** The store's 404 body, when it carries the typed shape. Anything else parses to
 *  undefined and the generic messages below stand. */
interface SkillMissBody {
    detail?: unknown
    type?: unknown
    suggestions?: unknown
    available_versions?: unknown
}

function parseSkillMissBody(body: string): SkillMissBody | undefined {
    try {
        const parsed: unknown = JSON.parse(body)
        return parsed && typeof parsed === 'object' ? (parsed as SkillMissBody) : undefined
    } catch {
        return undefined
    }
}

function typedArray<T>(value: unknown, isT: (item: unknown) => item is T): T[] {
    return Array.isArray(value) ? value.filter(isT) : []
}

const isString = (item: unknown): item is string => typeof item === 'string'
const isNumber = (item: unknown): item is number => typeof item === 'number'

/** Which kind of miss the message answers. Stamped on the errored `$mcp_tool_call`
 *  so "agents asking the store for a built-in skill" is its own line in the data,
 *  rather than hiding among the typos in one undifferentiated 404 count. */
export type SkillLookupMissKind = 'builtin' | 'unknown' | 'file' | 'version' | 'not_served'

export interface SkillLookupMiss {
    message: string
    kind: SkillLookupMissKind
}

/** What the caller knows about the built-in PostHog skill catalog, which the
 *  store knows nothing about. Optional at every call site, because a connection
 *  that never loaded the catalog cannot claim a name is absent from it. */
export interface BuiltInSkillHint {
    /** True when the name is in the built-in PostHog skill catalog loaded by the server. */
    isBuiltIn: (name: string) => boolean
    /** True when this connection can run `learn posthog:<skill>`. */
    learnAvailable: boolean
}

/**
 * Returns the plain not-found message for a skill lookup 404, or undefined for
 * anything else — a different tool, a different status, or a genuine failure
 * that must keep its own shape.
 *
 * The generic API error shape leads with "Request failed" and an upstream URL,
 * which reads as a service outage rather than a lookup miss. A model that draws
 * that conclusion stops calling the skill tools at all, so the miss has to name
 * itself and point at the tool that lists what exists.
 *
 * Built-in PostHog skills are a separate catalog the store never held, so a tool
 * description that says "load the `<name>` skill" sends an agent to `skill-get`
 * and the store answers 404. Pointing that agent at `skill-list` confirms the
 * wrong conclusion — that the skill does not exist — so a name the built-in
 * catalog knows says where the skill really lives instead.
 */
export function formatSkillLookupMiss(
    toolName: string,
    error: unknown,
    input: Record<string, unknown>,
    hint?: BuiltInSkillHint
): SkillLookupMiss | undefined {
    if (!SKILL_READ_TOOLS.has(toolName)) {
        return undefined
    }
    const apiError = findRecoverableApiError(error)
    if (!(apiError instanceof PostHogApiError) || apiError.status !== 404) {
        return undefined
    }

    // Without the name the caller asked for there is no message worth
    // substituting, so the generic error stands.
    const { skill_name: skillName, file_path: filePath, version } = input
    if (typeof skillName !== 'string' || !skillName) {
        return undefined
    }

    const missBody = parseSkillMissBody(apiError.body)
    // The detail echoes the name the caller asked for, so its text decides only when the body
    // carries none of the store's miss types. Other types, such as DRF's `invalid_request`, still
    // fall back to the text.
    const bodyType = missBody?.type
    const missType = typeof bodyType === 'string' && SKILL_MISS_TYPES.has(bodyType) ? bodyType : undefined
    const isFileMiss = missType
        ? missType === FILE_MISSING_TYPE
        : // nosemgrep: mcp-reads-api-error-fields-not-text
          apiError.body.includes(LEGACY_FILE_MISSING_DETAIL)
    if (typeof filePath === 'string' && filePath && isFileMiss) {
        // A file belongs to one version row, so the manifest worth reading is the
        // one for the version the caller asked for. An unpinned `skill-get`
        // returns the latest version's files, and a publish replaces the whole
        // set, so those paths can be absent at the pinned version.
        const pinnedVersion = typeof version === 'number' ? `, "version": ${version}` : ''
        return {
            kind: 'file',
            message: [
                `No file "${filePath}" in the skill "${skillName}".`,
                `Run \`call skill-get {"skill_name": "${skillName}"${pinnedVersion}}\` to see the skill's file manifest.`,
            ].join('\n'),
        }
    }

    // A 404 the name lookup did not produce says nothing about what the store
    // holds, because it can come from a route or a project the connection cannot
    // reach. Rewriting it would assert the skill is absent on evidence that does
    // not support the claim, so it keeps the generic shape.
    const isSkillMiss = missType
        ? missType === NAME_MISSING_TYPE || missType === VERSION_MISSING_TYPE
        : // nosemgrep: mcp-reads-api-error-fields-not-text
          apiError.body.includes(LEGACY_SKILL_MISSING_DETAIL)
    if (!isSkillMiss) {
        return undefined
    }

    // The store answers from the rows `skill-list` returns, so when it says which
    // lookup missed, that verdict is authoritative and its detail carries the
    // recovery the generic messages below can only guess at.
    const serverDetail = typeof missBody?.detail === 'string' ? missBody.detail : undefined

    const availableVersions = typedArray(missBody?.available_versions, isNumber)
    if (missBody?.type === VERSION_MISSING_TYPE && serverDetail && availableVersions.length > 0) {
        // Name the newest one the store holds: a run that pinned a version wants a
        // real version back, not an unpinned read that can race a mid-run publish.
        const newest = Math.max(...availableVersions)
        return {
            kind: 'version',
            message: [
                serverDetail,
                `Run \`call skill-get {"skill_name": "${skillName}", "version": ${newest}}\` to read the newest one.`,
            ].join('\n'),
        }
    }

    // A near-miss name is the common way a read fails on a skill the store holds,
    // and the agent cannot recover from a bare "not found" that denies a name
    // `skill-list` would show. A built-in name keeps the built-in message below:
    // a store name that merely reads like it is not where that skill lives.
    const suggestions = typedArray(missBody?.suggestions, isString)
    if (missBody?.type === NAME_MISSING_TYPE && serverDetail && suggestions.length > 0 && !hint?.isBuiltIn(skillName)) {
        return {
            kind: 'unknown',
            message: [
                serverDetail,
                `Run \`call skill-get {"skill_name": "${suggestions[0]}"}\` if that is the one you want, or \`call skill-list\` to see the skills that are available.`,
            ].join('\n'),
        }
    }

    // Both read tools take a `version`, and an older store returns the same
    // skill-level detail when the name resolves but the pinned version does not
    // exist. So a pinned read cannot be told the skill is absent: `skill-list`
    // would then list the skill the message just denied.
    if (typeof version === 'number') {
        return {
            kind: 'version',
            message: [
                `No version ${version} of the skill "${skillName}" in this project's skills store. The store answers the same way when the skill itself is missing.`,
                `Run \`call skill-get {"skill_name": "${skillName}"}\` to read the latest version, or \`call skill-list\` to see the skills that are available.`,
            ].join('\n'),
        }
    }

    // A pinned `version` proves the caller already holds a store skill, so the
    // version message above stands. A `file_path` proves nothing: the store
    // answers a file read on an unknown name with the same skill-level 404, so
    // that read lands here too.
    if (hint?.isBuiltIn(skillName)) {
        return {
            kind: 'builtin',
            message: hint.learnAvailable
                ? [
                      `"${skillName}" is a built-in PostHog skill, not a skill in this project's skills store.`,
                      `Run \`learn posthog:${skillName}\` to load it.`,
                  ].join('\n')
                : [
                      `"${skillName}" is a built-in PostHog skill, not a skill in this project's skills store, and this connection cannot load built-in skills.`,
                      `Read it from your installed PostHog skills (\`.agents/skills/${skillName}/SKILL.md\`) if you have them. Otherwise continue with the tool description.`,
                  ].join('\n'),
        }
    }

    return {
        kind: 'unknown',
        message: [
            `No skill named "${skillName}" in this project's skills store.`,
            'Run `call skill-list` to see the skills that are available.',
        ].join('\n'),
    }
}
