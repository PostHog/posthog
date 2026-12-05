import './hogBudget.scss'

import { useRef } from 'react'

import {
    InputGroup,
    InputGroupAddon,
    InputGroupInput,
    InputGroupText,
    ToggleGroup,
    ToggleGroupItem,
} from '@posthog/quill'

import type { BudgetDraft } from './hogBudget'

export function HogBudgetControl({
    id,
    draft,
    invalid,
    disabled,
    onChange,
}: {
    id: string
    draft: BudgetDraft
    invalid?: boolean
    disabled?: boolean
    onChange: (draft: BudgetDraft) => void
}): JSX.Element {
    const amount = useRef<HTMLInputElement>(null)
    return (
        <div className="HogsBudgetControl">
            <ToggleGroup
                aria-label="Weekly budget"
                value={[draft.limited ? 'limit' : 'unlimited']}
                onValueChange={(next: string[]) => {
                    if (next[0] === 'limit' || next[0] === 'unlimited') {
                        const limited = next[0] === 'limit'
                        onChange({ ...draft, limited })
                        if (limited) {
                            requestAnimationFrame(() => amount.current?.focus())
                        }
                    }
                }}
            >
                <ToggleGroupItem value="unlimited" disabled={disabled} data-attr="hogs-budget-unlimited">
                    Unlimited
                </ToggleGroupItem>
                <ToggleGroupItem value="limit" disabled={disabled} data-attr="hogs-budget-limit">
                    Weekly limit
                </ToggleGroupItem>
            </ToggleGroup>
            {draft.limited && (
                <InputGroup size="sm" className="HogsBudgetControl__amount">
                    <InputGroupAddon align="inline-start">
                        <InputGroupText>$</InputGroupText>
                    </InputGroupAddon>
                    <InputGroupInput
                        ref={amount}
                        id={id}
                        type="number"
                        inputMode="numeric"
                        min={1}
                        step={1}
                        placeholder="25"
                        aria-label="Weekly limit in US dollars"
                        aria-invalid={invalid ? true : undefined}
                        disabled={disabled}
                        value={draft.amount}
                        onChange={(event) => onChange({ ...draft, amount: event.target.value })}
                    />
                    <InputGroupAddon align="inline-end">
                        <InputGroupText>per week</InputGroupText>
                    </InputGroupAddon>
                </InputGroup>
            )}
        </div>
    )
}
