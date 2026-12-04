import type { Rule } from './hogSections'

export type RuleDecision = 'Allow' | 'Ask' | 'Deny'

export interface RulePermission {
    decision: RuleDecision
    kind: string
}

export interface RuleRow {
    rule: Rule
    permission: RulePermission | null
    overriddenBy: Rule | null
}

const decisions: readonly string[] = ['Allow', 'Ask', 'Deny']

const actionNames: Record<string, string> = {
    'start-follow-up': 'starting follow-ups',
    'copy-change': 'copy-only changes',
    'slack-reply': 'replies in Slack',
    'slack-post-general': 'posts in #general',
    'merge-pr': 'pull request merges',
}

export function actionName(kind: string): string {
    return actionNames[kind] ?? kind.replace(/[-_]+/g, ' ').trim()
}

export function rulePermission(rule: Rule): RulePermission | null {
    const effect = rule.effect
    if (!effect || typeof effect !== 'object' || Array.isArray(effect)) {
        return null
    }
    const entries = Object.entries(effect)
    if (entries.length !== 1) {
        return null
    }
    const [decision, kind] = entries[0]
    const known = decisions.includes(decision) && typeof kind === 'string' && kind !== ''
    return known ? { decision: decision as RuleDecision, kind } : null
}

export function ruleRows(rules: Rule[]): RuleRow[] {
    const winners = new Map<string, Rule>()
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
