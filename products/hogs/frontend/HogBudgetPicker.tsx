import './hogBudget.scss'

import {
    Button,
    Field,
    FieldDescription,
    FieldError,
    FieldLabel,
    Popover,
    PopoverContent,
    PopoverTrigger,
} from '@posthog/quill'

import { type BudgetDraft, budgetLabel, draftWeeklyUsd, INVALID_BUDGET } from './hogBudget'
import { HogBudgetControl } from './HogBudgetControl'

export function HogBudgetPicker({
    draft,
    open,
    disabled,
    onOpenChange,
    onChange,
}: {
    draft: BudgetDraft
    open: boolean
    disabled?: boolean
    onOpenChange: (open: boolean) => void
    onChange: (draft: BudgetDraft) => void
}): JSX.Element {
    const weeklyUsd = draftWeeklyUsd(draft)
    const missingAmount = weeklyUsd === undefined
    const rejected = missingAmount && draft.amount.trim() !== ''
    return (
        <Popover open={open} onOpenChange={onOpenChange}>
            <PopoverTrigger
                render={
                    <Button
                        type="button"
                        size="sm"
                        disabled={disabled}
                        aria-invalid={missingAmount ? true : undefined}
                        data-attr="hogs-create-budget"
                    />
                }
            >
                Budget: {missingAmount ? 'enter an amount' : budgetLabel(weeklyUsd)}
            </PopoverTrigger>
            <PopoverContent side="top" align="start" className="HogsBudgetPopover">
                <Field>
                    <FieldLabel htmlFor="hogs-create-budget-amount">Weekly budget</FieldLabel>
                    <HogBudgetControl
                        id="hogs-create-budget-amount"
                        draft={draft}
                        invalid={rejected}
                        onChange={onChange}
                    />
                    {rejected ? (
                        <FieldError>{INVALID_BUDGET}</FieldError>
                    ) : (
                        <FieldDescription>
                            When this week’s spend reaches the limit, new runs wait for the reset on Monday at 00:00
                            UTC.
                        </FieldDescription>
                    )}
                </Field>
            </PopoverContent>
        </Popover>
    )
}
