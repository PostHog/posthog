import type { HogBudgetApi } from './generated/api.schemas'

const whole = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', maximumFractionDigits: 0 })
const cents = new Intl.NumberFormat('en-US', { style: 'currency', currency: 'USD', minimumFractionDigits: 2 })

export function usd(value: number): string {
    return Number.isInteger(value) ? whole.format(value) : cents.format(value)
}

export function budgetReached(budget: HogBudgetApi | null): boolean {
    return budget?.limit_usd != null && budget.spent_usd >= budget.limit_usd
}

export function budgetShare(budget: HogBudgetApi): number {
    if (budget.limit_usd == null) {
        return 0
    }
    if (budget.limit_usd <= 0) {
        return 100
    }
    return Math.min(100, (budget.spent_usd / budget.limit_usd) * 100)
}

export function resetDay(resetsAt: string): string {
    return new Date(resetsAt).toLocaleDateString('en-US', { weekday: 'long', timeZone: 'UTC' })
}

export function budgetAmount(budget: HogBudgetApi): string {
    const spent = cents.format(budget.spent_usd)
    return budget.limit_usd == null ? `${spent} this week` : `${spent} of ${usd(budget.limit_usd)} this week`
}

export function budgetNote(budget: HogBudgetApi): string {
    const reset = `Resets ${resetDay(budget.resets_at)}`
    const limitPart =
        budget.limit_usd == null ? 'No weekly limit' : budgetReached(budget) ? `Budget used. ${reset}` : reset
    const parts = budget.complete ? [limitPart] : [limitPart, 'Leaves out runs that are not measured']
    return parts.join('. ') + '.'
}

export function budgetUsedNotice(resetsAt: string): string {
    const date = new Date(resetsAt)
    const day = date.toLocaleDateString('en-US', { weekday: 'long', month: 'long', day: 'numeric', timeZone: 'UTC' })
    return `The weekly budget is used. It resets on ${day}, at 00:00 UTC.`
}

export interface BudgetDraft {
    limited: boolean
    amount: string
}

export const INVALID_BUDGET = 'Enter a whole dollar amount of $1 or more.'

export function budgetDraft(weeklyUsd: number | null): BudgetDraft {
    return weeklyUsd == null ? { limited: false, amount: '' } : { limited: true, amount: String(weeklyUsd) }
}

export function draftWeeklyUsd(draft: BudgetDraft): number | null | undefined {
    if (!draft.limited) {
        return null
    }
    const text = draft.amount.trim()
    const wholeDollars = /^\d+$/.test(text) && Number(text) >= 1
    return wholeDollars ? Number(text) : undefined
}

export function budgetLabel(weeklyUsd: number | null): string {
    return weeklyUsd == null ? 'Unlimited' : `${usd(weeklyUsd)} per week`
}
