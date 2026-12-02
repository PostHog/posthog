import { useActions, useValues } from 'kea'

import {
    Button,
    Credenza,
    CredenzaBody,
    CredenzaClose,
    CredenzaContent,
    CredenzaDescription,
    CredenzaFooter,
    CredenzaHeader,
    CredenzaTitle,
    Field,
    FieldLabel,
    FieldLegend,
    FieldSet,
    Input,
    RadioGroup,
    RadioGroupItem,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Textarea,
} from '@posthog/quill'

import { type AccountViewTemplateSource, accountViewTemplatesConfigLogic } from './accountViewTemplatesConfigLogic'

const EVERYONE = 'everyone'
const SOURCE_OPTIONS: { value: AccountViewTemplateSource; label: string }[] = [
    { value: 'blank', label: 'Blank' },
    { value: 'view', label: 'Copy from an account view' },
]

export function AccountViewTemplateDialog({ projectId }: { projectId: number }): JSX.Element {
    const logic = accountViewTemplatesConfigLogic({ projectId })
    const { dialogOpen, draft, draftDisabledReason, editingTemplateId, roles, saving, dashboardViews } =
        useValues(logic)
    const { closeDialog, setDraft, saveTemplate } = useActions(logic)

    const roleOptions = [
        { value: EVERYONE, label: 'Everyone' },
        ...roles.map((role) => ({ value: role.id, label: role.name })),
    ]
    const viewOptions = dashboardViews.map((view) => ({ value: view.id, label: view.name }))

    return (
        <Credenza
            open={dialogOpen}
            onOpenChange={(open: boolean) => {
                if (!open && !saving) {
                    closeDialog()
                }
            }}
        >
            <CredenzaContent className="sm:max-w-128">
                <CredenzaHeader>
                    <CredenzaTitle>{editingTemplateId ? 'Edit template' : 'New template'}</CredenzaTitle>
                    <CredenzaDescription>
                        People start new dashboards v2 account views from this template.
                    </CredenzaDescription>
                </CredenzaHeader>
                <CredenzaBody>
                    <form
                        id="account-view-template-form"
                        className="flex flex-col gap-4"
                        onSubmit={(event) => {
                            event.preventDefault()
                            saveTemplate()
                        }}
                    >
                        <Field>
                            <FieldLabel htmlFor="account-view-template-name">Name</FieldLabel>
                            <Input
                                id="account-view-template-name"
                                value={draft.name}
                                maxLength={400}
                                onChange={(event: React.ChangeEvent<HTMLInputElement>) =>
                                    setDraft({ name: event.target.value })
                                }
                                data-attr="account-view-template-name"
                            />
                        </Field>
                        <Field>
                            <FieldLabel htmlFor="account-view-template-description">Description</FieldLabel>
                            <Textarea
                                id="account-view-template-description"
                                value={draft.description}
                                onChange={(event: React.ChangeEvent<HTMLTextAreaElement>) =>
                                    setDraft({ description: event.target.value })
                                }
                                data-attr="account-view-template-description"
                            />
                        </Field>
                        <Field>
                            <FieldLabel htmlFor="account-view-template-role">Shown to</FieldLabel>
                            <Select
                                value={draft.roleId ?? EVERYONE}
                                onValueChange={(value: unknown) =>
                                    setDraft({ roleId: value === EVERYONE ? null : (value as string) })
                                }
                            >
                                <SelectTrigger
                                    id="account-view-template-role"
                                    className="w-full"
                                    data-attr="account-view-template-role"
                                >
                                    <SelectValue>
                                        {(selected: string) =>
                                            roleOptions.find((option) => option.value === selected)?.label ??
                                            'Deleted role'
                                        }
                                    </SelectValue>
                                </SelectTrigger>
                                <SelectContent>
                                    {roleOptions.map((option) => (
                                        <SelectItem key={option.value} value={option.value}>
                                            {option.label}
                                        </SelectItem>
                                    ))}
                                </SelectContent>
                            </Select>
                        </Field>
                        {editingTemplateId ? null : (
                            <FieldSet>
                                <FieldLegend variant="label">Content</FieldLegend>
                                <RadioGroup
                                    value={draft.source}
                                    onValueChange={(value: unknown) =>
                                        setDraft({ source: value as AccountViewTemplateSource })
                                    }
                                >
                                    {SOURCE_OPTIONS.map((option) => (
                                        <Field key={option.value} orientation="horizontal">
                                            <RadioGroupItem
                                                id={`account-view-template-source-${option.value}`}
                                                value={option.value}
                                                disabledReason={
                                                    option.value === 'view' && viewOptions.length === 0
                                                        ? 'You have no dashboards v2 account views to copy'
                                                        : undefined
                                                }
                                            />
                                            <FieldLabel htmlFor={`account-view-template-source-${option.value}`}>
                                                {option.label}
                                            </FieldLabel>
                                        </Field>
                                    ))}
                                </RadioGroup>
                                {draft.source === 'view' ? (
                                    <Select
                                        value={draft.sourceViewId}
                                        onValueChange={(value: unknown) => setDraft({ sourceViewId: value as string })}
                                    >
                                        <SelectTrigger
                                            aria-label="Account view to copy"
                                            className="w-full"
                                            data-attr="account-view-template-source-view"
                                        >
                                            <SelectValue placeholder="Pick a view">
                                                {(selected: string | null) =>
                                                    viewOptions.find((option) => option.value === selected)?.label ??
                                                    'Pick a view'
                                                }
                                            </SelectValue>
                                        </SelectTrigger>
                                        <SelectContent>
                                            {viewOptions.map((option) => (
                                                <SelectItem key={option.value} value={option.value}>
                                                    {option.label}
                                                </SelectItem>
                                            ))}
                                        </SelectContent>
                                    </Select>
                                ) : null}
                            </FieldSet>
                        )}
                    </form>
                </CredenzaBody>
                <CredenzaFooter>
                    <CredenzaClose render={<Button variant="outline" />} disabled={saving}>
                        Cancel
                    </CredenzaClose>
                    <Button
                        variant="primary"
                        type="submit"
                        form="account-view-template-form"
                        loading={saving}
                        disabledReason={draftDisabledReason ?? undefined}
                        data-attr="account-view-template-save"
                    >
                        {editingTemplateId ? 'Save' : 'Create template'}
                    </Button>
                </CredenzaFooter>
            </CredenzaContent>
        </Credenza>
    )
}
