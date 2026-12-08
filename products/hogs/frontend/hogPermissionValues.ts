import type {
    HogNeedApi,
    HogPermissionGroupApi,
    HogPermissionRowApi,
    HogPermissionValueEnumApi,
    HogTopicStateApi,
} from './generated/api.schemas'

export const PERMISSION_VALUES: readonly HogPermissionValueEnumApi[] = ['Allow', 'Ask', 'Deny']

export const POSTHOG_CHANGES_GROUP = 'posthog_changes'

export function permissionValue(value: string): HogPermissionValueEnumApi | undefined {
    return PERMISSION_VALUES.find((known) => known === value)
}

export function underAllowAll(group: HogPermissionGroupApi, allowAll: boolean): boolean {
    return allowAll && group.key === POSTHOG_CHANGES_GROUP
}

export function fromAllowAll(row: HogPermissionRowApi): boolean {
    return row.effective_value !== row.value
}

export function confirmsDefault(row: HogPermissionRowApi): boolean {
    return !!row.note && row.value === 'Ask'
}

const REPOSITORY_LIMIT = 'github-other-repositories'

export function limitsRepositories(row: HogPermissionRowApi): boolean {
    return row.key === REPOSITORY_LIMIT && !!row.detail?.length
}

export function rowNote(row: HogPermissionRowApi, value: HogPermissionValueEnumApi): string | null {
    if (row.note) {
        return row.note
    }
    const names = row.detail ?? []
    if (!names.length) {
        return null
    }
    return value === 'Deny' ? `Only ${names.join(', ')}` : names.join(', ')
}

export function changedPermissions(state: Pick<HogTopicStateApi, 'permissions'>): HogPermissionRowApi[] {
    return (state.permissions ?? []).flatMap((group) => group.rows.filter((row) => row.value !== row.default))
}

const POSTHOG_ACCESS_PREFIX = 'posthog-access:'

const ACTION_NAMES: Record<string, string> = {
    'start-follow-up': 'starting follow-ups',
    'user-reply': 'replies in your inbox',
    'topic-reply': 'replies to other Hogs',
    'slack-reply': 'replies in Slack',
    'slack-post-general': 'posts in #general',
    'github-reply': 'replies on GitHub',
    'linear-reply': 'replies in Linear',
    'jira-reply': 'replies in Jira',
    'gitlab-reply': 'replies on GitLab',
    'posthog-reply': 'replies in PostHog',
}

export function actionName(kind: string): string {
    if (kind.startsWith(POSTHOG_ACCESS_PREFIX)) {
        return `changes to ${kind.slice(POSTHOG_ACCESS_PREFIX.length).replace(/_/g, ' ')}`
    }
    return ACTION_NAMES[kind] ?? kind.replace(/[-_]+/g, ' ').trim()
}

export function isPostHogAccessNeed(need: HogNeedApi): boolean {
    const choices = new Set(need.options.map((option) => option.id))
    return need.kind === 'approval' && choices.has('allow') && choices.has('deny')
}
