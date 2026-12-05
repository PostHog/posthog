import './hogBudget.scss'

import { useActions, useValues } from 'kea'

import { Button, Progress, Skeleton } from '@posthog/quill'

import { budgetAmount, budgetNote, budgetShare } from './hogBudget'
import { hogBudgetLogic } from './hogBudgetLogic'
import { hogSettingsLogic } from './hogSettingsLogic'

export function HogBudgetLine({ project, hog }: { project: number; hog: string }): JSX.Element {
    const logic = hogBudgetLogic({ project, hog })
    const { budget, budgetError, reached } = useValues(logic)
    const { loadBudget } = useActions(logic)
    const { openSettings } = useActions(hogSettingsLogic({ project, hog }))
    const change = (
        <Button
            size="xs"
            variant="link-muted"
            data-attr="hogs-overview-budget-change"
            onClick={() => openSettings('budget')}
        >
            Change
        </Button>
    )
    if (!budget) {
        return (
            <section className="HogsBudget" aria-label="Weekly budget">
                {budgetError ? (
                    <div className="HogsBudget__line">
                        <span className="HogsBudget__note">{budgetError}</span>
                        <Button size="xs" variant="link-muted" onClick={() => loadBudget()}>
                            Retry
                        </Button>
                    </div>
                ) : (
                    <Skeleton className="HogsBudget__skeleton" />
                )}
            </section>
        )
    }
    const limited = budget.limit_usd != null
    return (
        <section className="HogsBudget" aria-label="Weekly budget" data-reached={reached ? '' : undefined}>
            <div className="HogsBudget__line">
                <span className="HogsBudget__amount">{budgetAmount(budget)}</span>
                {change}
            </div>
            {limited && (
                <Progress
                    className="HogsBudget__bar"
                    value={budgetShare(budget)}
                    variant={reached ? 'warning' : 'default'}
                    aria-label="Share of the weekly budget used"
                />
            )}
            <p className="HogsBudget__note">{budgetNote(budget)}</p>
        </section>
    )
}
