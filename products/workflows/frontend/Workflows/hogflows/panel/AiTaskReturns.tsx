import { useActions, useValues } from 'kea'
import { useEffect, useState } from 'react'

import { IconPlus, IconX } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonInput, LemonSelect } from '@posthog/lemon-ui'

import { workflowLogic } from '../../workflowLogic'
import {
    AI_TASK_BUILT_IN_RESULTS,
    OutputMapping,
    WORKFLOW_VARIABLE_TYPE_OPTIONS,
    hogFlowOutputMappingLogic,
    sanitizeAgentFieldName,
} from './hogFlowOutputMappingLogic'

// Mirrors the tasks API caps (RESULT_BYTE_CAP, RESULT_STRING_CAP): past them the result is cut silently.
const RESULT_BYTE_CAP = 4096
const RESULT_STRING_CAP = 1500

function worstCaseBytes(fields: { name: string; type?: string }[]): number {
    return fields.reduce((sum, { name, type }) => {
        const value = type === 'number' ? 20 : type === 'boolean' ? 5 : type === 'json' ? 0 : RESULT_STRING_CAP + 2
        return sum + name.length + 4 + value
    }, 2)
}

function KeyInput({ name, onCommit }: { name: string; onCommit: (name: string) => void }): JSX.Element {
    const [draft, setDraft] = useState(name)
    useEffect(() => setDraft(name), [name])
    const commit = (): void => {
        if (draft !== name) {
            onCommit(draft)
        }
        // A refused name (one another field already uses) snaps back to the saved one.
        setDraft(name)
    }
    return (
        <LemonInput
            size="small"
            value={draft}
            placeholder="report_dates"
            onChange={(value) => setDraft(sanitizeAgentFieldName(value))}
            onBlur={commit}
            onPressEnter={commit}
        />
    )
}

export function AiTaskReturns(): JSX.Element {
    const { logicProps, workflow } = useValues(workflowLogic)
    const { mappings } = useValues(hogFlowOutputMappingLogic(logicProps))
    const { setAgentField, setVariableType, setVariableDescription, addMapping, removeMapping } = useActions(
        hogFlowOutputMappingLogic(logicProps)
    )

    const variableFor = (key: string): NonNullable<typeof workflow.variables>[number] | undefined =>
        workflow.variables?.find((v) => v.key === key)
    const rows = mappings.map((mapping: OutputMapping, index) => {
        const builtIn = AI_TASK_BUILT_IN_RESULTS.find((result) => result.result_path === mapping.result_path)
        return {
            mapping,
            index,
            builtIn,
            // A saved mapping of the whole result or a result field, such as `run_id`, stays as it is until removed.
            isResultMapping: !!mapping.key && mapping.result_path !== `output.${mapping.key}`,
            label: builtIn?.label ?? (mapping.result_path || 'Whole result'),
        }
    })
    const agentFields = rows.filter((row) => !row.builtIn && !row.isResultMapping && row.mapping.key)
    const hasJsonField = agentFields.some((row) => variableFor(row.mapping.key)?.type === 'json')
    const overBudget =
        worstCaseBytes(
            agentFields.map((row) => ({ name: row.mapping.key, type: variableFor(row.mapping.key)?.type }))
        ) > RESULT_BYTE_CAP

    return (
        <div className="flex flex-col gap-2 w-full">
            {rows.length > 0 && (
                <div className="grid grid-cols-[1fr_9rem_1.5fr_auto] gap-1 items-center">
                    <span className="text-xs text-secondary font-semibold">Key</span>
                    <span className="text-xs text-secondary font-semibold">Type</span>
                    <span className="text-xs text-secondary font-semibold">What the agent puts here</span>
                    <span />
                    {rows.map(({ mapping, index, builtIn, isResultMapping, label }) => {
                        const variable = variableFor(mapping.key)
                        const remove = (
                            <LemonButton
                                key={`remove-${index}`}
                                size="small"
                                icon={<IconX />}
                                tooltip="Remove field"
                                onClick={() => removeMapping(index)}
                            />
                        )
                        if (builtIn || isResultMapping) {
                            return [
                                builtIn ? (
                                    <KeyInput
                                        key={`name-${index}`}
                                        name={mapping.key}
                                        onCommit={(name) => setAgentField(index, name)}
                                    />
                                ) : (
                                    <code key={`name-${index}`} className="text-xs px-2">
                                        {mapping.key}
                                    </code>
                                ),
                                <span key={`type-${index}`} className="text-xs text-secondary px-2">
                                    {label}
                                </span>,
                                <span key={`desc-${index}`} />,
                                builtIn ? <span key={`remove-${index}`} /> : remove,
                            ]
                        }
                        return [
                            <KeyInput
                                key={`name-${index}`}
                                name={mapping.key}
                                onCommit={(name) => setAgentField(index, name)}
                            />,
                            <LemonSelect
                                key={`type-${index}`}
                                size="small"
                                options={WORKFLOW_VARIABLE_TYPE_OPTIONS}
                                value={
                                    WORKFLOW_VARIABLE_TYPE_OPTIONS.find((o) => o.value === variable?.type)?.value ??
                                    'string'
                                }
                                disabledReason={!mapping.key ? 'Name the field first.' : undefined}
                                onChange={(type) => type && setVariableType(mapping.key, type)}
                            />,
                            <LemonInput
                                key={`desc-${index}`}
                                size="small"
                                value={variable?.description ?? ''}
                                placeholder="Describe the value"
                                maxLength={200}
                                disabledReason={!mapping.key ? 'Name the field first.' : undefined}
                                onChange={(description) => setVariableDescription(mapping.key, description)}
                            />,
                            remove,
                        ]
                    })}
                </div>
            )}
            <div className="flex flex-wrap gap-1">
                <LemonButton size="small" type="secondary" icon={<IconPlus />} onClick={() => addMapping()}>
                    Add field
                </LemonButton>
            </div>
            {agentFields.length > 0 && (
                <span className="text-xs text-secondary">
                    Each field is saved as a workflow variable, such as{' '}
                    <code>{`{variables.${agentFields[0].mapping.key}}`}</code>.
                </span>
            )}
            {(overBudget || hasJsonField) && (
                <LemonBanner type="warning">
                    The workflow keeps about 4 KB from the agent, and anything past that is cut off.{' '}
                    {overBudget
                        ? `Each text field can hold up to ${RESULT_STRING_CAP} characters, so remove a text field or switch one to a number or true or false.`
                        : 'A JSON field has no fixed size, so describe a small shape for it.'}
                </LemonBanner>
            )}
        </div>
    )
}
