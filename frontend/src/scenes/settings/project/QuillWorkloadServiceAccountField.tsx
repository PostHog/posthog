import { Field as KeaField } from 'kea-forms'

import { IconPlus } from '@posthog/icons'
import {
    Button,
    Field,
    FieldDescription,
    FieldError,
    Input,
    Label,
    Select,
    SelectContent,
    SelectItem,
    SelectSeparator,
    SelectTrigger,
    SelectValue,
} from '@posthog/quill'

import { NEW_SERVICE_ACCOUNT, NO_SERVICE_ACCOUNT, NO_SERVICE_ACCOUNT_LABEL } from './workloadTrustPoliciesLogic'

export function QuillWorkloadServiceAccountField({
    accounts,
    creating,
    name,
    onNameChange,
    onStartCreating,
    onCancelCreating,
    onCreate,
    loading,
    createDisabledReason,
    help,
}: {
    accounts: { value: string; label: string }[]
    creating: boolean
    name: string
    onNameChange: (name: string) => void
    onStartCreating: () => void
    onCancelCreating: () => void
    onCreate: () => void
    loading: boolean
    createDisabledReason: string | undefined
    help: string
}): JSX.Element {
    return (
        <KeaField name="service_account_id" noStyle>
            {({ id, value, onChange, error }) => (
                <Field data-invalid={error ? true : undefined}>
                    <Label htmlFor={id}>Service account</Label>
                    {creating ? (
                        <div className="flex flex-wrap gap-2 w-full">
                            <Input
                                id={id}
                                className="flex-1 min-w-40"
                                placeholder="Deploys"
                                value={name}
                                maxLength={150}
                                autoFocus
                                onChange={(event) => onNameChange(event.target.value)}
                                onKeyDown={(event) => {
                                    if (event.key === 'Enter') {
                                        event.preventDefault()
                                        onCreate()
                                    }
                                }}
                                data-attr="workload-trust-policy-new-service-account-name"
                            />
                            <Button
                                variant="outline"
                                onClick={onCreate}
                                loading={loading}
                                disabledReason={createDisabledReason}
                                data-attr="workload-trust-policy-create-service-account"
                            >
                                Create
                            </Button>
                            <Button variant="link-muted" onClick={onCancelCreating}>
                                Cancel
                            </Button>
                        </div>
                    ) : (
                        <Select<string | null>
                            items={[
                                { value: NO_SERVICE_ACCOUNT, label: NO_SERVICE_ACCOUNT_LABEL },
                                ...accounts,
                                { value: NEW_SERVICE_ACCOUNT, label: 'Create a service account' },
                            ]}
                            value={value ?? NO_SERVICE_ACCOUNT}
                            onValueChange={(next) =>
                                next === NEW_SERVICE_ACCOUNT
                                    ? onStartCreating()
                                    : onChange(next === NO_SERVICE_ACCOUNT ? null : next)
                            }
                        >
                            <SelectTrigger
                                id={id}
                                className="w-full"
                                disabledReason={loading ? 'Loading service accounts' : undefined}
                                data-attr="workload-trust-policy-service-account"
                            >
                                <SelectValue placeholder="Choose a service account" />
                            </SelectTrigger>
                            <SelectContent>
                                <SelectItem value={NO_SERVICE_ACCOUNT}>{NO_SERVICE_ACCOUNT_LABEL}</SelectItem>
                                {accounts.map((account) => (
                                    <SelectItem key={account.value} value={account.value}>
                                        {account.label}
                                    </SelectItem>
                                ))}
                                {accounts.length ? <SelectSeparator /> : null}
                                <SelectItem value={NEW_SERVICE_ACCOUNT}>
                                    <IconPlus />
                                    Create a service account
                                </SelectItem>
                            </SelectContent>
                        </Select>
                    )}
                    <FieldDescription>{help}</FieldDescription>
                    {error && <FieldError>{error}</FieldError>}
                </Field>
            )}
        </KeaField>
    )
}
