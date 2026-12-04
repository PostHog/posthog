import { Form, Field as KeaField } from 'kea-forms'

import {
    Button,
    Dialog,
    DialogBody,
    DialogContent,
    DialogFooter,
    DialogHeader,
    DialogTitle,
    Field,
    FieldDescription,
    FieldError,
    FieldLabel,
    Input,
    Label,
    Select,
    SelectContent,
    SelectItem,
    SelectTrigger,
    SelectValue,
    Text,
} from '@posthog/quill'

import { PayGateMini } from 'lib/components/PayGateMini/PayGateMini'

import type { WorkloadJobSettingsApi, WorkloadProviderApi } from '~/generated/core/api.schemas'
import { AvailableFeature } from '~/types'

import { WorkloadConditionRows } from './WorkloadConditionRows'
import { WorkloadProviderIcon } from './WorkloadProviderIcon'
import { WorkloadSetupSnippet } from './WorkloadSetupSnippet'
import { WorkloadSubjectFields } from './WorkloadSubjectFields'
import { workloadTrustPoliciesLogic } from './workloadTrustPoliciesLogic'

export function QuillWorkloadTrustPolicyModal({
    isOpen,
    isNew,
    onClose,
    setup,
    hasUnsavedInput,
    isSubmitting,
    onSubmit,
    providers,
    isCustomIssuer,
    issuerHelp,
    showConditions,
    scopeSearchTerm,
    onScopeSearchTermChange,
    scopeRows,
}: {
    isOpen: boolean
    isNew: boolean
    onClose: () => void
    /** Set once a new policy is saved, to show how to set up the job instead of the form. */
    setup: { provider: WorkloadProviderApi; jobSettings: WorkloadJobSettingsApi } | null
    hasUnsavedInput: boolean
    isSubmitting: boolean
    onSubmit: () => void
    providers: WorkloadProviderApi[]
    isCustomIssuer: boolean
    issuerHelp: string
    showConditions: boolean
    scopeSearchTerm: string
    onScopeSearchTermChange: (searchTerm: string) => void
    scopeRows: JSX.Element[]
}): JSX.Element {
    return (
        <Dialog
            open={isOpen}
            onOpenChange={(open, details) => {
                // A stray click outside must not throw away a half-filled policy.
                if (!open && !(hasUnsavedInput && details.reason === 'outside-press')) {
                    onClose()
                }
            }}
        >
            <DialogContent className="sm:max-w-160">
                {setup ? (
                    <>
                        <DialogHeader>
                            <DialogTitle>Set up the workload</DialogTitle>
                        </DialogHeader>
                        <DialogBody>
                            <WorkloadSetupSnippet provider={setup.provider} jobSettings={setup.jobSettings} />
                        </DialogBody>
                        <DialogFooter>
                            <Button variant="primary" onClick={onClose} data-attr="workload-trust-policy-setup-done">
                                Done
                            </Button>
                        </DialogFooter>
                    </>
                ) : (
                    <>
                        <DialogHeader>
                            <DialogTitle>{isNew ? 'Add trusted workload' : 'Edit trusted workload'}</DialogTitle>
                        </DialogHeader>
                        <DialogBody>
                            <Form
                                logic={workloadTrustPoliciesLogic}
                                formKey="editingPolicy"
                                className="flex flex-col gap-4"
                            >
                                <KeaField name="provider" noStyle>
                                    {({ value, onChange, error }) => (
                                        <Field data-invalid={error ? true : undefined}>
                                            <Label>Provider</Label>
                                            <Select
                                                items={providers.map((provider) => ({
                                                    value: provider.key,
                                                    label: provider.name,
                                                }))}
                                                value={value || null}
                                                disabled={!isNew}
                                                onValueChange={(next: string | null) => {
                                                    if (next) {
                                                        onChange(next)
                                                    }
                                                }}
                                            >
                                                <SelectTrigger
                                                    className="w-full"
                                                    aria-label="Provider"
                                                    data-attr="workload-trust-policy-provider"
                                                >
                                                    <SelectValue />
                                                </SelectTrigger>
                                                <SelectContent>
                                                    {providers.map((provider) => (
                                                        <SelectItem
                                                            key={provider.key}
                                                            value={provider.key}
                                                            data-attr={`workload-trust-policy-provider-${provider.key}`}
                                                        >
                                                            <WorkloadProviderIcon providerKey={provider.key} />
                                                            {provider.name}
                                                        </SelectItem>
                                                    ))}
                                                </SelectContent>
                                            </Select>
                                            {!isNew && (
                                                <FieldDescription>A policy's provider can't change.</FieldDescription>
                                            )}
                                            {error && <FieldError>{error}</FieldError>}
                                        </Field>
                                    )}
                                </KeaField>
                                {isCustomIssuer ? (
                                    <PayGateMini feature={AvailableFeature.CUSTOM_OIDC_ISSUERS}>
                                        <KeaField name="issuer" noStyle>
                                            {({ id, value, onChange, error }) => (
                                                <Field data-invalid={error ? true : undefined}>
                                                    <FieldLabel htmlFor={id}>Issuer URL</FieldLabel>
                                                    <Input
                                                        id={id}
                                                        value={value ?? ''}
                                                        onChange={(event) => onChange(event.target.value)}
                                                        placeholder="https://auth.example.com"
                                                        data-attr="workload-trust-policy-issuer"
                                                    />
                                                    <FieldDescription>{issuerHelp}</FieldDescription>
                                                    {error && <FieldError>{error}</FieldError>}
                                                </Field>
                                            )}
                                        </KeaField>
                                    </PayGateMini>
                                ) : null}
                                <WorkloadSubjectFields />
                                {showConditions ? (
                                    <KeaField name="conditions" noStyle>
                                        {({ error }) => (
                                            <Field data-invalid={error ? true : undefined}>
                                                <Label>
                                                    {isCustomIssuer ? 'Required claims' : 'Which runs can get a token'}
                                                </Label>
                                                <FieldDescription>
                                                    A token matches only when it meets every condition.
                                                </FieldDescription>
                                                <WorkloadConditionRows />
                                                {error && <FieldError>{error}</FieldError>}
                                            </Field>
                                        )}
                                    </KeaField>
                                ) : null}
                                <KeaField name="name" noStyle>
                                    {({ id, value, onChange, error }) => (
                                        <Field data-invalid={error ? true : undefined}>
                                            <FieldLabel htmlFor={id}>Name</FieldLabel>
                                            <Input
                                                id={id}
                                                value={value ?? ''}
                                                onChange={(event) => onChange(event.target.value)}
                                                placeholder="Production deploys"
                                                maxLength={200}
                                            />
                                            {error && <FieldError>{error}</FieldError>}
                                        </Field>
                                    )}
                                </KeaField>
                                <KeaField name="scopes" noStyle>
                                    {({ error }) => (
                                        <Field data-invalid={error ? true : undefined}>
                                            <Label>Scopes</Label>
                                            <FieldDescription>
                                                Every token from this policy gets these scopes. Scopes that would let a
                                                token outlive itself aren't available.
                                            </FieldDescription>
                                            <Input
                                                type="search"
                                                placeholder="Search scopes"
                                                aria-label="Search scopes"
                                                value={scopeSearchTerm}
                                                onChange={(event) => onScopeSearchTermChange(event.target.value)}
                                            />
                                            <div className="flex flex-col gap-2">
                                                {scopeRows.length === 0 ? (
                                                    <Text size="xs" variant="muted" render={<p className="m-0" />}>
                                                        No scopes match your search.
                                                    </Text>
                                                ) : (
                                                    scopeRows
                                                )}
                                            </div>
                                            {error && <FieldError>{error}</FieldError>}
                                        </Field>
                                    )}
                                </KeaField>
                            </Form>
                        </DialogBody>
                        <DialogFooter>
                            <Button variant="outline" onClick={onClose}>
                                Cancel
                            </Button>
                            <Button
                                variant="primary"
                                loading={isSubmitting}
                                disabledReason={!hasUnsavedInput ? 'No changes to save' : undefined}
                                onClick={onSubmit}
                                data-attr="workload-trust-policy-save"
                            >
                                {isNew ? 'Add trusted workload' : 'Save'}
                            </Button>
                        </DialogFooter>
                    </>
                )}
            </DialogContent>
        </Dialog>
    )
}
