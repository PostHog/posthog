import { Node } from '@xyflow/react'
import { useActions } from 'kea'

import { LemonInput, LemonSegmentedButton, LemonSelect } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'

import { hogFlowEditorLogic } from '../hogFlowEditorLogic'
import { HogFlowAction } from '../types'
import { StepSchemaErrors } from './components/StepSchemaErrors'

type ABTestAction = Extract<HogFlowAction, { type: 'ab_test' }>

export function StepABTestConfiguration({ node }: { node: Node<ABTestAction> }): JSX.Element {
    const action = node.data
    const [control, challenger] = action.config.arms
    const { setWorkflowAction } = useActions(hogFlowEditorLogic)

    const setConfig = (config: Partial<ABTestAction['config']>): void => {
        setWorkflowAction(action.id, { ...action, config: { ...action.config, ...config } })
    }

    const setControlWeight = (weight: number): void => {
        setConfig({
            arms: [
                { ...control, weight },
                { ...challenger, weight: 100 - weight },
            ],
        })
    }

    return (
        <div className="flex flex-col gap-3">
            <StepSchemaErrors />

            <LemonField.Pure
                label="Challenger"
                help="Each person gets control or the challenger, and keeps it for the rest of the test."
            >
                <LemonSegmentedButton
                    size="small"
                    fullWidth
                    value={challenger.holdout ? 'holdout' : 'email'}
                    onChange={(kind) => setConfig({ arms: [control, { ...challenger, holdout: kind === 'holdout' }] })}
                    options={[
                        { value: 'email', label: 'Different steps' },
                        { value: 'holdout', label: 'Holdout', tooltip: 'People in this arm are sent nothing.' },
                    ]}
                />
            </LemonField.Pure>

            <LemonField.Pure label="Control share" help={`The challenger gets the other ${100 - control.weight}%.`}>
                <LemonInput
                    type="number"
                    size="small"
                    min={1}
                    max={99}
                    value={control.weight}
                    onChange={(value) => setControlWeight(Math.round(value ?? 0))}
                    suffix={<span>%</span>}
                    data-attr="workflow-ab-test-control-weight"
                />
            </LemonField.Pure>

            <LemonField.Pure label="Winning metric">
                <LemonSelect
                    size="small"
                    value={action.config.metric}
                    onChange={(metric) => setConfig({ metric })}
                    options={[
                        { value: 'conversion', label: "The workflow's conversion goal" },
                        { value: 'clicks', label: 'Link clicks' },
                    ]}
                />
            </LemonField.Pure>
        </div>
    )
}
