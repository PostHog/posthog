import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'

import { autoresearchLimitsPartialUpdate, autoresearchLimitsRetrieve } from './generated/api'
import type { ProjectLimitsApi } from './generated/api.schemas'
import { budgetDraftProblem, trainingBudgetLogic, trainingBudgetStatus } from './trainingBudgetLogic'

jest.mock('./generated/api', () => ({
    autoresearchLimitsRetrieve: jest.fn(),
    autoresearchLimitsPartialUpdate: jest.fn(),
}))

const mockRetrieve = autoresearchLimitsRetrieve as jest.Mock
const mockUpdate = autoresearchLimitsPartialUpdate as jest.Mock

const LIMITS: ProjectLimitsApi = {
    max_training_runs_per_day: 3,
    training_runs_used: 1,
    next_slot_at: null,
    max_iterations_per_run: 10,
    max_live_pipelines: 3,
    live_pipelines: 1,
    max_training_spend_usd_per_month: 100,
    training_spend_ceiling_usd_per_month: 100,
    training_spend_usd: 12.5,
    training_spend_resets_at: '2026-04-01T00:00:00Z',
    max_training_runs_per_day_source: 'code',
    max_iterations_per_run_source: 'code',
    max_live_pipelines_source: 'code',
    max_training_spend_usd_per_month_source: 'code',
}

const PROJECT_BUDGET: Partial<ProjectLimitsApi> = {
    max_training_spend_usd_per_month: 40,
    max_training_spend_usd_per_month_source: 'project_setting',
}

describe('trainingBudgetLogic', () => {
    it.each<[string, Partial<ProjectLimitsApi>, string]>([
        [
            'under the budget',
            {},
            'At the budget, new training runs stop. Runs in progress finish, and models keep scoring. The maximum for this project is $100.',
        ],
        [
            'at the maximum budget',
            { training_spend_usd: 100.4 },
            'No new training run can start until Apr 1. Runs in progress finish, and models keep scoring. The maximum for this project is $100.',
        ],
        [
            'at a budget the project set below the maximum',
            { ...PROJECT_BUDGET, training_spend_usd: 40 },
            'No new training run can start until Apr 1, unless you raise the budget. Runs in progress finish, and models keep scoring. The maximum for this project is $100.',
        ],
        [
            'the project set a budget of 0',
            { ...PROJECT_BUDGET, max_training_spend_usd_per_month: 0, training_spend_usd: 0 },
            'Training is off because the budget is $0. Raise it to train models. The maximum for this project is $100.',
        ],
        [
            'staff turned training off',
            { max_training_spend_usd_per_month: 0, training_spend_ceiling_usd_per_month: 0, training_spend_usd: 0 },
            'Training is turned off for this project. Contact support to turn it on.',
        ],
    ])('status when %s', (_name, overrides, expected) => {
        expect(trainingBudgetStatus({ ...LIMITS, ...overrides })).toEqual(expected)
    })

    it.each<[string, number | undefined, string | undefined]>([
        ['a budget under the maximum', 25, undefined],
        ['0, which turns training off', 0, undefined],
        ['an empty input', undefined, 'Enter a whole number of dollars from 0 to 100'],
        ['a budget above the maximum', 101, 'Enter a whole number of dollars from 0 to 100'],
        ['a fraction of a dollar', 12.5, 'Enter a whole number of dollars from 0 to 100'],
        ['the current budget', 100, 'Change the budget to save'],
    ])('save is blocked for %s only when invalid', (_name, draft, expected) => {
        expect(budgetDraftProblem(draft, LIMITS)).toEqual(expected)
    })

    describe('saving', () => {
        let logic: ReturnType<typeof trainingBudgetLogic.build>

        beforeEach(async () => {
            jest.clearAllMocks()
            initKeaTests()
            mockRetrieve.mockResolvedValue(LIMITS)
            logic = trainingBudgetLogic()
            logic.mount()
            await expectLogic(logic).toFinishAllListeners()
            logic.actions.startEditingBudget()
        })

        it('closes the form and shows the saved budget', async () => {
            mockUpdate.mockImplementation(async (_projectId, body) => ({
                ...LIMITS,
                max_training_spend_usd_per_month: body.max_training_spend_usd_per_month,
                max_training_spend_usd_per_month_source: 'project_setting',
            }))
            logic.actions.setBudgetDraft(40)
            logic.actions.saveBudget(40)
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values).toMatchObject({
                projectLimits: { max_training_spend_usd_per_month: 40 },
                editingBudget: false,
                savingBudget: false,
            })
        })

        it('keeps the form open when the server refuses the budget', async () => {
            mockUpdate.mockRejectedValue({ status: 400, detail: 'The budget can be at most $100.' })
            logic.actions.setBudgetDraft(40)
            logic.actions.saveBudget(40)
            await expectLogic(logic).toFinishAllListeners()

            expect(logic.values).toMatchObject({ projectLimits: LIMITS, editingBudget: true, savingBudget: false })
        })
    })
})
