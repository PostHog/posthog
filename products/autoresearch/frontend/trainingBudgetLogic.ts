import { MakeLogicType, actions, afterMount, connect, kea, listeners, path, reducers, selectors } from 'kea'
import { loaders } from 'kea-loaders'
import posthog from 'posthog-js'

import { dayjs } from 'lib/dayjs'
import { lemonToast } from 'lib/lemon-ui/LemonToast'
import { teamLogic } from 'scenes/teamLogic'

import { autoresearchLimitsPartialUpdate, autoresearchLimitsRetrieve } from './generated/api'
import type { ProjectLimitsApi } from './generated/api.schemas'

/** Why the typed budget cannot be saved, or undefined when it can. */
export function budgetDraftProblem(draft: number | undefined, limits: ProjectLimitsApi | null): string | undefined {
    if (!limits) {
        return 'The training budget is loading'
    }
    const ceiling = limits.training_spend_ceiling_usd_per_month
    if (draft === undefined || !Number.isInteger(draft) || draft < 0 || draft > ceiling) {
        return `Enter a whole number of dollars from 0 to ${ceiling}`
    }
    if (draft === limits.max_training_spend_usd_per_month) {
        return 'Change the budget to save'
    }
    return undefined
}

/** Whether the project has used its monthly training budget, so no new training run can start. */
export function isTrainingBudgetUsed(limits: ProjectLimitsApi): boolean {
    return limits.training_spend_usd >= limits.max_training_spend_usd_per_month
}

/** Whether the project can raise its training budget, because it is below the maximum staff allow. */
export function canRaiseTrainingBudget(limits: ProjectLimitsApi): boolean {
    return limits.max_training_spend_usd_per_month < limits.training_spend_ceiling_usd_per_month
}

/** The day the monthly training budget resets. It resets at midnight UTC, so the date is the UTC one. */
export function budgetResetDate(limits: ProjectLimitsApi): string {
    return dayjs.utc(limits.training_spend_resets_at).format('MMM D')
}

/** What the training budget does to training this month, and the most the project can set it to. */
export function trainingBudgetStatus(limits: ProjectLimitsApi): string {
    const ceiling = limits.training_spend_ceiling_usd_per_month
    if (ceiling === 0) {
        return 'Training is turned off for this project. Contact support to turn it on.'
    }
    const maximum = `The maximum for this project is $${ceiling}.`
    if (limits.max_training_spend_usd_per_month === 0) {
        return `Training is off because the budget is $0. Raise it to train models. ${maximum}`
    }
    if (isTrainingBudgetUsed(limits)) {
        const raise = canRaiseTrainingBudget(limits) ? ', unless you raise the budget' : ''
        return `No new training run can start until ${budgetResetDate(limits)}${raise}. Runs in progress finish, and models keep scoring. ${maximum}`
    }
    return `At the budget, new training runs stop. Runs in progress finish, and models keep scoring. ${maximum}`
}

export interface trainingBudgetLogicValues {
    currentTeamId: number | null
    projectLimits: ProjectLimitsApi | null
    projectLimitsLoading: boolean
    projectLimitsLoadFailed: boolean
    editingBudget: boolean
    budgetDraft: number | undefined
    savingBudget: boolean
    saveBudgetDisabledReason: string | undefined
}

export interface trainingBudgetLogicActions {
    loadProjectLimits: () => { value: true }
    loadProjectLimitsSuccess: (projectLimits: ProjectLimitsApi | null) => {
        projectLimits: ProjectLimitsApi | null
        payload?: any
    }
    loadProjectLimitsFailure: (error: string) => { error: string }
    startEditingBudget: () => { value: true }
    cancelEditingBudget: () => { value: true }
    setBudgetDraft: (budget: number | undefined) => { budget: number | undefined }
    // Null clears the project's budget, so the maximum applies.
    saveBudget: (budget: number | null) => { budget: number | null }
    saveBudgetSuccess: () => { value: true }
    saveBudgetFinished: () => { value: true }
}

export type trainingBudgetLogicType = MakeLogicType<trainingBudgetLogicValues, trainingBudgetLogicActions>

export const trainingBudgetLogic = kea<trainingBudgetLogicType>([
    path(['products', 'autoresearch', 'frontend', 'trainingBudgetLogic']),
    connect(() => ({
        values: [teamLogic, ['currentTeamId']],
    })),
    actions({
        startEditingBudget: true,
        cancelEditingBudget: true,
        setBudgetDraft: (budget: number | undefined) => ({ budget }),
        saveBudget: (budget: number | null) => ({ budget }),
        saveBudgetSuccess: true,
        saveBudgetFinished: true,
    }),
    loaders(({ values }) => ({
        projectLimits: [
            null as ProjectLimitsApi | null,
            {
                loadProjectLimits: async () => {
                    if (!values.currentTeamId) {
                        return null
                    }
                    return autoresearchLimitsRetrieve(String(values.currentTeamId))
                },
            },
        ],
    })),
    reducers({
        projectLimitsLoadFailed: [
            false,
            {
                loadProjectLimits: () => false,
                loadProjectLimitsFailure: () => true,
            },
        ],
        editingBudget: [
            false,
            {
                startEditingBudget: () => true,
                cancelEditingBudget: () => false,
                saveBudgetSuccess: () => false,
            },
        ],
        budgetDraft: [
            undefined as number | undefined,
            {
                setBudgetDraft: (_, { budget }) => budget,
            },
        ],
        savingBudget: [
            false,
            {
                saveBudget: () => true,
                saveBudgetFinished: () => false,
            },
        ],
    }),
    selectors({
        saveBudgetDisabledReason: [
            (s) => [s.budgetDraft, s.projectLimits, s.savingBudget],
            (
                budgetDraft: number | undefined,
                projectLimits: ProjectLimitsApi | null,
                savingBudget: boolean
            ): string | undefined =>
                savingBudget ? 'The budget is saving' : budgetDraftProblem(budgetDraft, projectLimits),
        ],
    }),
    listeners(({ actions, values }) => ({
        startEditingBudget: () => {
            actions.setBudgetDraft(values.projectLimits?.max_training_spend_usd_per_month)
        },
        saveBudget: async ({ budget }) => {
            const { currentTeamId, projectLimits } = values
            if (!currentTeamId) {
                actions.saveBudgetFinished()
                return
            }
            try {
                actions.loadProjectLimitsSuccess(
                    await autoresearchLimitsPartialUpdate(String(currentTeamId), {
                        max_training_spend_usd_per_month: budget,
                    })
                )
                actions.saveBudgetSuccess()
                // pinned: analytics event name. Renaming breaks insights built on it.
                posthog.capture('autoresearch training budget changed', {
                    max_training_spend_usd_per_month: budget,
                    previous_max_training_spend_usd_per_month: projectLimits?.max_training_spend_usd_per_month,
                    training_spend_ceiling_usd_per_month: projectLimits?.training_spend_ceiling_usd_per_month,
                })
                lemonToast.success('Training budget saved.')
            } catch (error: any) {
                posthog.capture('autoresearch model action failed', { action: 'training_budget' })
                lemonToast.error(
                    error?.detail ?? error?.data?.detail ?? "Couldn't save the training budget. Try again."
                )
            } finally {
                actions.saveBudgetFinished()
            }
        },
    })),
    afterMount(({ actions }) => {
        actions.loadProjectLimits()
    }),
])
