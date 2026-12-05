import { useState } from 'react'

import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaContent,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Field,
    FieldDescription,
    FieldError,
    FieldLabel,
    Input,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    ToggleGroup,
    ToggleGroupItem,
} from '@posthog/quill'

import { CHECKED_ACTIONS, OTHER_ACTION, type RuleDecision, ruleKind } from './hogRules'
import type { CommandEnvelope } from './replica'

const decisions: { value: RuleDecision; label: string }[] = [
    { value: 'Ask', label: 'Ask first' },
    { value: 'Allow', label: 'Allow' },
    { value: 'Deny', label: 'Block' },
]

const actionItems = [
    ...CHECKED_ACTIONS.map((action) => ({ value: action.kind, label: action.label })),
    { value: OTHER_ACTION, label: 'Something else' },
]

export function HogRuleForm({
    busy,
    error,
    onAdd,
    onClose,
}: {
    busy: boolean
    error: string | null
    onAdd: (command: CommandEnvelope['command']) => Promise<boolean>
    onClose: () => void
}): JSX.Element {
    const [text, setText] = useState('')
    const [action, setAction] = useState(OTHER_ACTION)
    const [decision, setDecision] = useState<RuleDecision>('Ask')
    const ready = Boolean(text.trim())
    const checked = action !== OTHER_ACTION
    return (
        <Credenza
            open
            onOpenChange={(open) => {
                if (!open) {
                    onClose()
                }
            }}
        >
            <CredenzaContent className="sm:max-w-115">
                <CredenzaHeader>
                    <CredenzaTitle>New rule</CredenzaTitle>
                </CredenzaHeader>
                <CredenzaBody>
                    <form
                        id="hogs-rule-form"
                        className="flex flex-col gap-4"
                        onSubmit={async (event) => {
                            event.preventDefault()
                            if (!ready || busy) {
                                return
                            }
                            const id = crypto.randomUUID()
                            const added = await onAdd({
                                kind: 'AddRule',
                                rule: {
                                    id,
                                    text: text.trim(),
                                    effect: { [decision]: ruleKind(action, text, id) },
                                    from_task: null,
                                    created_at: new Date().toISOString(),
                                },
                            })
                            if (added) {
                                onClose()
                            }
                        }}
                    >
                        <Field>
                            <FieldLabel htmlFor="hogs-rule-text">Rule</FieldLabel>
                            <Input
                                id="hogs-rule-text"
                                required
                                maxLength={500}
                                placeholder="Always ask before sending an email"
                                value={text}
                                onChange={(event) => setText(event.target.value)}
                            />
                        </Field>
                        <Field>
                            <FieldLabel htmlFor="hogs-rule-action">Action</FieldLabel>
                            <Select<string>
                                items={actionItems}
                                value={action}
                                onValueChange={(next) => setAction(next ?? OTHER_ACTION)}
                            >
                                <SelectTrigger id="hogs-rule-action" className="w-full">
                                    <SelectValue />
                                </SelectTrigger>
                                <SelectContent>
                                    {actionItems.map((item) => (
                                        <SelectItem key={item.value} value={item.value}>
                                            {item.label}
                                        </SelectItem>
                                    ))}
                                </SelectContent>
                            </Select>
                            <FieldDescription>
                                {checked
                                    ? 'PostHog checks this rule before the agent does this action.'
                                    : 'The agent reads this rule before each run and follows it.'}
                            </FieldDescription>
                        </Field>
                        <Field data-invalid={error ? true : undefined}>
                            <FieldLabel>When the agent wants to do it</FieldLabel>
                            <ToggleGroup
                                size="sm"
                                value={[decision]}
                                onValueChange={(next: string[]) => {
                                    const picked = decisions.find((option) => option.value === next[0])
                                    if (picked) {
                                        setDecision(picked.value)
                                    }
                                }}
                            >
                                {decisions.map((option) => (
                                    <ToggleGroupItem key={option.value} value={option.value}>
                                        {option.label}
                                    </ToggleGroupItem>
                                ))}
                            </ToggleGroup>
                            {error && <FieldError>{error}</FieldError>}
                        </Field>
                    </form>
                </CredenzaBody>
                <CredenzaFooter>
                    <Button type="button" variant="outline" onClick={onClose}>
                        Cancel
                    </Button>
                    <Button
                        type="submit"
                        form="hogs-rule-form"
                        variant="primary"
                        disabled={!ready || busy}
                        data-attr="hogs-rule-add"
                    >
                        Add rule
                    </Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    )
}
