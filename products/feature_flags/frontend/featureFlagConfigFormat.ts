import { isApprovalRequiredError } from 'lib/api-error'
import { FEATURE_FLAGS } from 'lib/constants'
import { lemonToast } from 'lib/lemon-ui/LemonToast/LemonToast'
import type { FeatureFlagsSet } from 'lib/logic/featureFlagLogic'
import { isObject } from 'lib/utils/guards'

import {
    FeatureFlagConfig,
    FeatureFlagFilters,
    FeatureFlagRulesV2Config,
    FeatureFlagRulesV2ReturnType,
    FeatureFlagRulesV2Rule,
    TeamPublicType,
    TeamType,
} from '~/types'

export type FeatureFlagConfigFormat = 'v1' | 'v2' | 'unsupported'

export const UNSUPPORTED_CONFIG_DISABLED_REASON =
    'This flag is stored in a configuration version this page cannot change.'
export const ARCHIVE_UNAVAILABLE_DISABLED_REASON = 'Archiving is not available for this flag yet.'
export const RESTORE_UNAVAILABLE_DISABLED_REASON = 'Restoring is not available for this flag yet.'
export const STALE_ROW_VERSION_RELOADED_MESSAGE = 'This flag changed elsewhere and has been reloaded.'

/** Mirrors the server's detector: no `version` or `1` is v1, `2` is v2, anything else is unsupported here. */
export function featureFlagConfigFormat(filters: FeatureFlagConfig | null | undefined): FeatureFlagConfigFormat {
    const version = filters?.version
    if (version === undefined || version === 1) {
        return 'v1'
    }
    if (version === 2) {
        return 'v2'
    }
    return 'unsupported'
}

export function isV1FeatureFlagConfig(filters: FeatureFlagConfig): filters is FeatureFlagFilters {
    return featureFlagConfigFormat(filters) === 'v1'
}

export function isRulesV2FeatureFlagConfig(filters: FeatureFlagConfig): filters is FeatureFlagRulesV2Config {
    return featureFlagConfigFormat(filters) === 'v2'
}

/** The server refuses `archived` on every config version but v1. */
export function canArchiveFeatureFlag(filters: FeatureFlagConfig | null | undefined): boolean {
    return featureFlagConfigFormat(filters) === 'v1'
}

/** The server refuses `deleted: false` on every config version but v1. */
export function canRestoreFeatureFlag(filters: FeatureFlagConfig | null | undefined): boolean {
    return featureFlagConfigFormat(filters) === 'v1'
}

/**
 * A write to a row in another config version must carry the row version. For a v1 row this returns
 * `{}`, so the write sends no version and the server applies it without a version check.
 */
export function rowVersionToken(
    flag: { filters?: FeatureFlagConfig | null; version?: number | null } | null | undefined
): { version?: number } {
    return !flag || featureFlagConfigFormat(flag.filters) === 'v1' || flag.version == null
        ? {}
        : { version: flag.version }
}

export function isStaleRowVersionError(token: { version?: number }, error: any): boolean {
    return token.version !== undefined && error?.status === 409 && !isApprovalRequiredError(error)
}

// The conflicting write may have replaced the whole document, so a stale row version reloads the flag.
export function reloadIfStaleRowVersion(token: { version?: number }, error: any, reload: () => void): boolean {
    if (!isStaleRowVersionError(token, error)) {
        return false
    }
    lemonToast.error(error?.detail || STALE_ROW_VERSION_RELOADED_MESSAGE)
    reload()
    return true
}

// A disable approval policy gates deleting an enabled flag, because a deleted flag serves no one.
function showDeleteApprovalRequired(error: any): boolean {
    if (!isApprovalRequiredError(error)) {
        return false
    }
    void import('scenes/approvals/ApprovalRequiredBanner').then(({ showApprovalRequiredToast }) =>
        showApprovalRequiredToast(error.data.change_request_id, 'delete this flag', error.data.code)
    )
    return true
}

/**
 * The `deleteWithUndo` options for a flag. A row in another config version refuses `id`, so the body is `deleted`
 * and the row version only, and there is no Undo for a flag the server will not restore.
 */
export function featureFlagDeleteOptions(
    flag: { filters?: FeatureFlagConfig | null; version?: number | null },
    reload: () => void
): { payload: { version?: number }; undoable: boolean; handleError: (error: any) => boolean } {
    const versioned = rowVersionToken(flag)
    return {
        payload: versioned,
        undoable: canRestoreFeatureFlag(flag.filters),
        handleError: (error) => reloadIfStaleRowVersion(versioned, error, reload) || showDeleteApprovalRequired(error),
    }
}

export function featureFlagConfigFormatLabel(filters: FeatureFlagConfig | null | undefined): string {
    const version = filters?.version
    switch (featureFlagConfigFormat(filters)) {
        case 'v1':
            return 'Config v1'
        case 'v2':
            return 'Rules v2'
        default:
            return typeof version === 'number' ? `Config v${version} (unsupported)` : 'Unsupported config'
    }
}

/** The rules v2 create contract rejects `evaluation_contexts`, so a project that requires them rejects every rules v2 create. */
export function rulesV2CreateDisabledReason(
    team: TeamPublicType | TeamType | null,
    enabledFeatures: FeatureFlagsSet
): string | null {
    return enabledFeatures[FEATURE_FLAGS.FLAG_EVALUATION_TAGS] && team?.require_evaluation_contexts
        ? "This project requires evaluation contexts on new flags, and rules v2 flags can't set them yet."
        : null
}

export const RULES_V2_EDITABLE_RETURN_TYPES: FeatureFlagRulesV2ReturnType[] = ['boolean', 'string', 'number', 'object']

export function isRulesV2Value(value: unknown, returnType: FeatureFlagRulesV2ReturnType): boolean {
    switch (returnType) {
        case 'boolean':
            return typeof value === 'boolean'
        case 'string':
            return typeof value === 'string' && value !== ''
        case 'number':
            return typeof value === 'number' && Math.abs(value) <= Number.MAX_SAFE_INTEGER
        case 'object':
            return isObject(value)
        default:
            return false
    }
}

function isRulesV2EditableRule(rule: FeatureFlagRulesV2Rule, returnType: FeatureFlagRulesV2ReturnType): boolean {
    switch (rule.rule_type) {
        case 'targeted_release':
        case 'percentage_rollout':
            return isRulesV2Value(rule.value, returnType)
        case 'experiment':
            return rule.variants.every((variant) => isRulesV2Value(variant.value, returnType))
        default:
            return false
    }
}

/**
 * Whether the rules v2 editor is on and can edit this document: a return type it authors, person assignment, and
 * rules it can show. Anything else stays read-only, so a save never rewrites what the editor cannot represent.
 */
export function isRulesV2EditableConfig(filters: FeatureFlagConfig, enabledFeatures: FeatureFlagsSet): boolean {
    return (
        !!enabledFeatures[FEATURE_FLAGS.FEATURE_FLAG_RULES_V2_EDITOR] &&
        isRulesV2FeatureFlagConfig(filters) &&
        RULES_V2_EDITABLE_RETURN_TYPES.includes(filters.return_type) &&
        filters.aggregation_group_type_index == null &&
        // The editor offers only true and false as a boolean default, so it can't keep a stored null one.
        !(filters.return_type === 'boolean' && filters.default_value === null) &&
        filters.rules.every((rule) => isRulesV2EditableRule(rule, filters.return_type))
    )
}
