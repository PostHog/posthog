import { Node } from '@xyflow/react'
import { useActions, useValues } from 'kea'

import { IconArrowRight } from '@posthog/icons'
import { LemonBanner, LemonSegmentedButton, LemonSelect, LemonSlider } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'
import { LemonRadio } from 'lib/lemon-ui/LemonRadio'

import { workflowLogic } from '../../workflowLogic'
import { pathColor } from '../editor/tile-canvas/tileCanvasModel'
import { AB_TEST_GOAL_WINDOW, abTestGoalWindow, abTestJudgingWindow } from '../editor/tile-canvas/timeFromTrigger'
import { hogFlowEditorLogic } from '../hogFlowEditorLogic'
import { HogFlowAction } from '../types'
import { abTestArmLabel } from '../workflowBranches'
import { ConversionGoalEditor } from './components/ConversionGoalEditor'
import { ABTestDraftConfig } from './types'

export type ABTestDraftAction = Extract<HogFlowAction, { type: 'ab_test' }> & { config: ABTestDraftConfig }

const SPLIT_PRESETS = [50, 80, 90]

export function StepABTestConfiguration({ node }: { node: Node<ABTestDraftAction> }): JSX.Element {
    const action = node.data
    const [control, challenger] = action.config.arms
    const { workflow, actionValidationErrorsById } = useValues(workflowLogic)
    const { setWorkflowAction } = useActions(hogFlowEditorLogic)

    const issues = actionValidationErrorsById[action.id]?.schema?.issues ?? []
    const armsError = issues.find((issue) => issue.path[1] === 'arms')?.message
    const metricError = issues.find((issue) => issue.path[1] === 'metric')?.message
    const goalError = issues.find((issue) => issue.path[1] === 'goal')?.message
    const { judgedAfterDays, unevenWaits } = abTestJudgingWindow(workflow, action)

    const firstStepName = (index: number): string => {
        if (index === 1 && challenger.holdout) {
            return 'Sends nothing'
        }
        const edge = workflow.edges.find((e) => e.from === action.id && e.type === 'branch' && e.index === index)
        return workflow.actions.find((a) => a.id === edge?.to)?.name ?? 'No step yet'
    }

    const setConfig = (config: Partial<ABTestDraftConfig>): void => {
        setWorkflowAction(action.id, { ...action, config: { ...action.config, ...config } })
    }

    // Clamped so the editor can never produce an arm with no people in it.
    const setControlWeight = (value: number): void => {
        const weight = Math.min(99, Math.max(1, Math.round(value)))
        setConfig({
            arms: [
                { ...control, weight },
                { ...challenger, weight: 100 - weight },
            ],
        })
    }

    return (
        <div className="flex flex-col gap-4">
            <div className="text-xs text-secondary">Draft: starts when you publish</div>

            <LemonField.Pure label="Split" error={armsError}>
                <div className="flex items-center gap-3">
                    <LemonSlider
                        className="flex-1"
                        min={1}
                        max={99}
                        value={control.weight}
                        onChange={setControlWeight}
                    />
                    <LemonSegmentedButton
                        size="xsmall"
                        value={SPLIT_PRESETS.includes(control.weight) ? control.weight : undefined}
                        onChange={setControlWeight}
                        options={SPLIT_PRESETS.map((weight) => ({ value: weight, label: `${weight}/${100 - weight}` }))}
                        data-attr="workflow-ab-test-split-preset"
                    />
                </div>
                <div className="flex flex-col gap-1">
                    {action.config.arms.map((arm, index) => (
                        <div key={arm.key} className="flex items-center gap-2 text-sm">
                            <span
                                className="size-2 shrink-0 rounded-full"
                                style={{ backgroundColor: pathColor({ type: 'branch', index }) }}
                            />
                            <span className="w-20 shrink-0 font-semibold">{abTestArmLabel(action, index)}</span>
                            <span className="w-10 shrink-0 text-right tabular-nums">{arm.weight}%</span>
                            <IconArrowRight className="shrink-0 text-secondary" />
                            <span className="truncate text-secondary">{firstStepName(index)}</span>
                        </div>
                    ))}
                </div>
            </LemonField.Pure>

            <LemonField.Pure label="Challenger">
                <LemonRadio
                    value={challenger.holdout ? 'holdout' : 'steps'}
                    onChange={(kind) => setConfig({ arms: [control, { ...challenger, holdout: kind === 'holdout' }] })}
                    options={[
                        {
                            value: 'steps',
                            label: 'Send something else',
                            description: 'The challenger runs the steps on its own branch.',
                        },
                        {
                            value: 'holdout',
                            label: 'Send nothing (holdout)',
                            description: "Shows the true lift of control's messages.",
                        },
                    ]}
                    data-attr="workflow-ab-test-challenger"
                />
            </LemonField.Pure>

            <LemonField.Pure
                label="Winning metric"
                error={metricError}
                help={
                    action.config.metric === 'conversion'
                        ? "Share of people in each arm who reach the goal below. It starts with the workflow goal's events and filters over a window of 7 days at most. Changes here only affect this test."
                        : 'Share of people in each arm who click a link in an email on their branch within 24h.'
                }
            >
                <LemonSelect
                    size="small"
                    value={action.config.metric}
                    onChange={(metric) =>
                        setConfig(
                            metric === 'conversion'
                                ? {
                                      metric,
                                      goal: action.config.goal ?? {
                                          ...workflow.conversion,
                                          window: abTestGoalWindow(workflow.conversion?.window),
                                      },
                                  }
                                : { metric }
                        )
                    }
                    options={[
                        { value: 'conversion', label: 'Conversion goal' },
                        { value: 'clicks', label: 'Link clicks' },
                    ]}
                    data-attr="workflow-ab-test-metric"
                />
            </LemonField.Pure>

            {action.config.metric === 'conversion' && (
                // Not the field's error prop, which would mark every input in the goal editor as invalid.
                <LemonField.Pure label="Goal">
                    <ConversionGoalEditor
                        conversion={action.config.goal}
                        onChange={(goal) => setConfig({ goal })}
                        pageKey={`ab-test-goal-${action.id}`}
                        defaultWindow={AB_TEST_GOAL_WINDOW}
                    />
                    {goalError && <LemonField.Error error={goalError} />}
                </LemonField.Pure>
            )}

            <LemonField.Pure label="How it's judged">
                {unevenWaits && (
                    <LemonBanner type="warning" className="mb-2">
                        One branch waits much longer than the other, so the result compares when messages arrive as well
                        as what they say.
                    </LemonBanner>
                )}
                <div className="flex flex-col gap-1 rounded border bg-surface-secondary p-3 text-xs text-secondary">
                    <span className="font-semibold text-primary" data-attr="workflow-ab-test-judged-after">
                        {judgedAfterDays === null
                            ? "A wait on one branch has no fixed end, so the judging time can't be worked out."
                            : `Judged ${judgedAfterDays} ${judgedAfterDays === 1 ? 'day' : 'days'} after each person enters: the longer branch's waits plus the goal window.`}
                    </span>
                    <span>
                        Checked every hour. A winner needs 95% confidence and either 7 days with 100 people per arm, or
                        1 day with 1,000 people per arm.
                    </span>
                    <span>No winner is picked while bounces or spam complaints get worse.</span>
                    <span>
                        Once there is a winner, new people get the winning arm. People already in the test finish their
                        arm.
                    </span>
                </div>
            </LemonField.Pure>
        </div>
    )
}
