import { useActions, useValues } from 'kea'

import { LemonButton, LemonInput, LemonSkeleton } from '@posthog/lemon-ui'

import { LemonProgress } from 'lib/lemon-ui/LemonProgress'

import type { ProjectLimitsApi } from './generated/api.schemas'
import { SectionCard } from './pipeline/SectionCard'
import { budgetResetDate, isTrainingBudgetUsed, trainingBudgetLogic, trainingBudgetStatus } from './trainingBudgetLogic'

/** This month's training spend for the whole project against its budget, with the budget edit. */
export function TrainingBudgetCard(): JSX.Element {
    const { projectLimits, projectLimitsLoading, projectLimitsLoadFailed, editingBudget } =
        useValues(trainingBudgetLogic)
    const { loadProjectLimits, startEditingBudget } = useActions(trainingBudgetLogic)

    return (
        <SectionCard
            title="Training spend this month"
            actions={
                projectLimits && !editingBudget ? (
                    <LemonButton
                        type="secondary"
                        size="small"
                        onClick={startEditingBudget}
                        disabledReason={
                            projectLimits.training_spend_ceiling_usd_per_month === 0
                                ? 'Training is turned off for this project. Contact support to turn it on.'
                                : undefined
                        }
                        data-attr="autoresearch-training-budget-edit"
                    >
                        Change budget
                    </LemonButton>
                ) : null
            }
        >
            {projectLimits ? (
                <>
                    <TrainingSpend limits={projectLimits} />
                    {editingBudget && <BudgetForm limits={projectLimits} />}
                </>
            ) : projectLimitsLoadFailed && !projectLimitsLoading ? (
                <div className="flex flex-wrap items-center gap-2 text-sm">
                    Couldn't load this month's training spend.
                    <LemonButton
                        type="secondary"
                        size="xsmall"
                        onClick={loadProjectLimits}
                        data-attr="autoresearch-training-budget-retry"
                    >
                        Retry
                    </LemonButton>
                </div>
            ) : (
                <LemonSkeleton className="h-12" />
            )}
        </SectionCard>
    )
}

function TrainingSpend({ limits }: { limits: ProjectLimitsApi }): JSX.Element {
    const budget = limits.max_training_spend_usd_per_month
    const used = isTrainingBudgetUsed(limits)
    return (
        <div className="flex flex-col gap-2" data-attr="autoresearch-training-budget">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
                <span className="text-lg font-semibold">
                    ${limits.training_spend_usd.toFixed(2)}{' '}
                    <span className="text-sm font-normal text-secondary">of ${budget}</span>
                </span>
                <span className="text-xs text-secondary">Resets on {budgetResetDate(limits)}</span>
            </div>
            <LemonProgress
                percent={budget > 0 ? (limits.training_spend_usd / budget) * 100 : 100}
                bgColor="var(--color-bg-fill-tertiary)"
                strokeColor={used ? 'var(--danger)' : undefined}
            />
            <p className="text-xs text-secondary mb-0">{trainingBudgetStatus(limits)}</p>
        </div>
    )
}

function BudgetForm({ limits }: { limits: ProjectLimitsApi }): JSX.Element {
    const { budgetDraft, savingBudget, saveBudgetDisabledReason } = useValues(trainingBudgetLogic)
    const { setBudgetDraft, saveBudget, cancelEditingBudget } = useActions(trainingBudgetLogic)
    return (
        <div className="flex flex-col gap-1">
            <label htmlFor="autoresearch-training-budget-input" className="text-sm font-semibold">
                Monthly training budget
            </label>
            <div className="flex flex-wrap items-center gap-2">
                <LemonInput
                    id="autoresearch-training-budget-input"
                    type="number"
                    size="small"
                    prefix={<span className="text-secondary">$</span>}
                    min={0}
                    max={limits.training_spend_ceiling_usd_per_month}
                    step={1}
                    className="w-32"
                    value={budgetDraft}
                    onChange={setBudgetDraft}
                    autoFocus
                    data-attr="autoresearch-training-budget-input"
                />
                <LemonButton
                    type="primary"
                    size="small"
                    onClick={() => budgetDraft !== undefined && saveBudget(budgetDraft)}
                    loading={savingBudget}
                    disabledReason={saveBudgetDisabledReason}
                    data-attr="autoresearch-training-budget-save"
                >
                    Save
                </LemonButton>
                {limits.max_training_spend_usd_per_month_source === 'project_setting' && (
                    <LemonButton
                        type="secondary"
                        size="small"
                        onClick={() => saveBudget(null)}
                        disabledReason={savingBudget ? 'The budget is saving' : undefined}
                        data-attr="autoresearch-training-budget-use-maximum"
                    >
                        Use the maximum
                    </LemonButton>
                )}
                <LemonButton
                    type="tertiary"
                    size="small"
                    onClick={cancelEditingBudget}
                    disabledReason={savingBudget ? 'The budget is saving' : undefined}
                    data-attr="autoresearch-training-budget-cancel"
                >
                    Cancel
                </LemonButton>
            </div>
            <p className="text-xs text-secondary mb-0">
                Whole dollars, up to ${limits.training_spend_ceiling_usd_per_month}. Set 0 to turn training off.
            </p>
        </div>
    )
}
