import { Node } from '@xyflow/react'
import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { IconPlus } from '@posthog/icons'
import { Spinner, Tooltip } from '@posthog/lemon-ui'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { humanFriendlyNumber } from 'lib/utils/numbers'

import { workflowLogic } from '../../workflowLogic'
import { ConditionFilters, HogFlowConditionFilters } from '../filters/HogFlowConditionFilters'
import { useHogFlowBranchSelection } from '../HogFlowBranchSelection'
import { hogFlowEditorLogic } from '../hogFlowEditorLogic'
import { HogFlow, HogFlowAction } from '../types'
import { batchTriggerLogic } from './batchTriggerLogic'
import { StepSchemaErrors } from './components/StepSchemaErrors'
import { HogFlowBranchCard } from './HogFlowBranchCard'
import { getBranchRemovalDisabledReason, isCountableCondition, removeBranchEdge, useNameInputs } from './utils'

function ConditionAudienceEstimate({
    actionId,
    index,
    filters,
}: {
    actionId: string
    index: number
    filters: ConditionFilters
}): JSX.Element | null {
    const properties = filters?.properties
    // Counting persons, not sends, so this deliberately skips the email dedup the batch trigger applies.
    const { blastRadius, blastRadiusLoading, blastRadiusError } = useValues(
        batchTriggerLogic({
            id: `${actionId}-condition-${index}`,
            filters: { properties: Array.isArray(properties) ? properties : [] },
        })
    )

    if (blastRadiusLoading) {
        return <Spinner className="text-xs" />
    }

    // A failed estimate is not worth interrupting the person over: the condition itself is still valid.
    if (blastRadiusError || !blastRadius) {
        return null
    }

    const { affected, total } = blastRadius
    if (affected == null || total == null || total === 0) {
        return null
    }

    const percentage = (affected / total) * 100
    const roundedPercentage = percentage > 0 && percentage < 1 ? '<1' : humanFriendlyNumber(percentage, 1)

    return (
        <Tooltip title="Share of all persons matching this condition right now. Each person is checked again when they reach this step.">
            <span className="text-xs text-muted whitespace-nowrap">
                {roundedPercentage}% of persons ({humanFriendlyNumber(affected)} of {humanFriendlyNumber(total)})
            </span>
        </Tooltip>
    )
}

export function StepConditionalBranchConfiguration({
    node,
}: {
    node: Node<Extract<HogFlowAction, { type: 'conditional_branch' }>>
}): JSX.Element {
    const action = node.data
    const conditions = action.config.conditions ?? []

    const { edgesByActionId } = useValues(hogFlowEditorLogic)
    const { triggerAction } = useValues(workflowLogic)
    // Other trigger types start the run with a synthetic event, so its properties are not worth pointing at.
    const readsTriggerEvent = triggerAction?.config.type === 'event' || triggerAction?.config.type === 'internal-event'
    const { setWorkflowAction, setWorkflowActionEdges } = useActions(hogFlowEditorLogic)
    const { setSelectedBranch } = useHogFlowBranchSelection()

    const nodeEdges = edgesByActionId[action.id] ?? []

    const setConditions = (
        conditions: Extract<HogFlowAction, { type: 'conditional_branch' }>['config']['conditions']
    ): void => {
        // For condition modifiers we need to setup the branches as well
        setWorkflowAction(action.id, {
            ...action,
            config: { ...action.config, conditions },
        })
    }

    const { localNames: localConditionNames, handleNameChange } = useNameInputs(conditions, setConditions)

    const [branchEdges, nonBranchEdges] = useMemo(() => {
        const branchEdges: HogFlow['edges'] = []
        const nonBranchEdges: HogFlow['edges'] = []

        nodeEdges?.forEach((edge) => {
            if (edge.type === 'branch' && edge.from === action.id) {
                branchEdges.push(edge)
            } else {
                nonBranchEdges.push(edge)
            }
        })

        return [branchEdges.sort((a, b) => (a.index ?? 0) - (b.index ?? 0)), nonBranchEdges]
    }, [nodeEdges, action.id])

    const continueEdge = nodeEdges.find((edge) => edge.type === 'continue' && edge.from === action.id)

    const addCondition = (): void => {
        if (!continueEdge) {
            throw new Error('Continue edge not found')
        }

        setConditions([...conditions, { filters: {} }])
        setWorkflowActionEdges(action.id, [
            ...branchEdges,
            {
                from: action.id,
                to: continueEdge.to,
                type: 'branch',
                index: conditions.length,
            },
            ...nonBranchEdges,
        ])
    }

    const removeCondition = (index: number): void => {
        setSelectedBranch(null)
        setConditions(conditions.filter((_, i) => i !== index))
        // Branch edges come first as they are sorted to show on the left
        setWorkflowActionEdges(action.id, [...removeBranchEdge(branchEdges, index), ...nonBranchEdges])
    }

    return (
        <div className="flex flex-col gap-3">
            <StepSchemaErrors />
            <p className="mb-0 text-secondary">
                Conditions run from top to bottom. The first match sets the path.
                {readsTriggerEvent && ' Event properties are read from the event that triggered the workflow.'}
            </p>
            {conditions.map((condition, index) => {
                return (
                    <HogFlowBranchCard
                        key={index}
                        actionId={action.id}
                        index={index}
                        name={localConditionNames[index] || ''}
                        onNameChange={(value) => handleNameChange(index, value)}
                        placeholder={`Condition ${index + 1}`}
                        ariaLabel={`Condition ${index + 1} name`}
                        onRemove={() => removeCondition(index)}
                        removeDisabledReason={getBranchRemovalDisabledReason(branchEdges, index, edgesByActionId)}
                        headerAddon={
                            isCountableCondition(condition.filters) && (
                                <ConditionAudienceEstimate
                                    actionId={action.id}
                                    index={index}
                                    filters={condition.filters}
                                />
                            )
                        }
                    >
                        <HogFlowConditionFilters
                            filtersKey={`condition-branch-condition-${action.id}-${index}`}
                            filters={condition.filters ?? {}}
                            setFilters={(filters) =>
                                setConditions(
                                    conditions.map((condition, i) =>
                                        i === index ? { ...condition, filters: filters ?? {} } : condition
                                    )
                                )
                            }
                        />
                    </HogFlowBranchCard>
                )
            })}

            <LemonButton type="secondary" icon={<IconPlus />} onClick={() => addCondition()}>
                Add condition
            </LemonButton>
        </div>
    )
}
