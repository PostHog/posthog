import type { HogRuleApi } from './generated/api.schemas'

export type RuleDecision = 'Allow' | 'Ask' | 'Deny'

export interface RulePermission {
    decision: RuleDecision
    kind: string
}

export interface RuleRow {
    rule: HogRuleApi
    permission: RulePermission | null
    overriddenBy: HogRuleApi | null
}

export interface EnforcedRuleRow extends RuleRow {
    permission: RulePermission
}

const decisions: readonly RuleDecision[] = ['Allow', 'Ask', 'Deny']

export const RULE_ACTIONS: { kind: string; label: string; name: string }[] = [
    { kind: 'start-follow-up', label: 'Start a follow-up task', name: 'starting follow-ups' },
    { kind: 'user-reply', label: 'Send a reply in your inbox', name: 'replies in your inbox' },
    { kind: 'topic-reply', label: 'Send a reply to another Hog', name: 'replies to other Hogs' },
    { kind: 'slack-reply', label: 'Send a reply in Slack', name: 'replies in Slack' },
    { kind: 'slack-post-general', label: 'Post in #general on Slack', name: 'posts in #general' },
    { kind: 'github-reply', label: 'Send a reply on GitHub', name: 'replies on GitHub' },
    { kind: 'linear-reply', label: 'Send a reply in Linear', name: 'replies in Linear' },
    { kind: 'jira-reply', label: 'Send a reply in Jira', name: 'replies in Jira' },
    { kind: 'gitlab-reply', label: 'Send a reply on GitLab', name: 'replies on GitLab' },
    { kind: 'posthog-reply', label: 'Send a reply in PostHog', name: 'replies in PostHog' },
]

export function actionName(kind: string): string {
    if (kind.startsWith('posthog-access:')) {
        return `changes to ${kind.slice('posthog-access:'.length).replace(/_/g, ' ')}`
    }
    return RULE_ACTIONS.find((action) => action.kind === kind)?.name ?? kind.replace(/[-_]+/g, ' ').trim()
}

export function rulePermission(rule: HogRuleApi): RulePermission | null {
    const effect = rule.effect
    if (!effect || typeof effect !== 'object' || Array.isArray(effect)) {
        return null
    }
    const entries = Object.entries(effect)
    if (entries.length !== 1) {
        return null
    }
    const [name, kind] = entries[0]
    const decision = decisions.find((known) => known === name)
    return decision && typeof kind === 'string' && kind !== '' ? { decision, kind } : null
}

export function ruleRows(rules: HogRuleApi[]): RuleRow[] {
    const winners = new Map<string, HogRuleApi>()
    const permissions = rules.map(rulePermission)
    permissions.forEach((permission, index) => {
        if (permission) {
            winners.set(permission.kind, rules[index])
        }
    })
    return rules.map((rule, index) => {
        const permission = permissions[index]
        const winner = permission ? winners.get(permission.kind) : undefined
        return { rule, permission, overriddenBy: winner && winner !== rule ? winner : null }
    })
}

export function enforcedRuleRows(rules: HogRuleApi[]): EnforcedRuleRow[] {
    return ruleRows(rules).filter((row): row is EnforcedRuleRow => row.permission !== null)
}
