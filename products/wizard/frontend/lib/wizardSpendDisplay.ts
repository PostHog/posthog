import { humanFriendlyCurrency } from 'lib/utils/numbers'

// Savings are estimates, so cents would claim a precision the audit does not have.
export function formatSpendDollars(amount: number): string {
    return humanFriendlyCurrency(Math.round(amount), 0)
}

export function formatSpendRange(low: number, high: number): string {
    const lowText = formatSpendDollars(low)
    const highText = formatSpendDollars(high)
    return lowText === highText ? lowText : `${lowText} to ${highText}`
}
