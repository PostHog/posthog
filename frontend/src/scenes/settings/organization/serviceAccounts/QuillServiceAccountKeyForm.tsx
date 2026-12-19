import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'

import {
    Button,
    Collapsible,
    CollapsibleTrigger,
    CollapsibleContent,
    Input,
    Select,
    SelectTrigger,
    SelectValue,
    SelectContent,
    SelectItem,
    Text,
    Textarea,
} from '@posthog/quill'

import { ScopeAccessGroup } from 'lib/components/ScopeAccessRow/ScopeAccessGroup'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { API_KEY_SCOPE_PRESETS } from 'lib/scopes'
import { organizationLogic } from 'scenes/organizationLogic'
import { QuillSettingFormField } from 'scenes/settings/components/QuillSettingFormField'
import { keyExpirationOptions } from 'scenes/settings/user/personalAPIKeysUtils'
import { QuillScopeTargetCombobox } from 'scenes/settings/user/scopes/ScopeAccessSelector/QuillScopeTargetCombobox'

import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'

export function QuillServiceAccountKeyForm(props: ServiceAccountLogicProps): JSX.Element {
    const logic = serviceAccountLogic(props)
    const { keyForm, isKeyFormSubmitting, keyWriteError, scopeSearch, scopeGroups, selectedKey } = useValues(logic)
    const { setScopeSearch, setScopeAccess, setScopePreset, setKeyFormValue } = useActions(logic)
    const { currentOrganization } = useValues(organizationLogic)
    const { isCloudOrDev } = useValues(preflightLogic)
    const expirationOptions = keyExpirationOptions(selectedKey?.expires_at ?? null)
    const advancedCount =
        Number(keyForm.expiration !== 'never') + Number(!!keyForm.scoped_teams?.length) + Number(!!keyForm.description)

    return (
        <Form logic={serviceAccountLogic} props={props} formKey="keyForm" enableFormOnSubmit>
            <fieldset disabled={isKeyFormSubmitting} className="flex flex-col gap-4 border-0 p-0 m-0 min-w-0">
                <QuillSettingFormField name="label" label="Label">
                    {({ id, value, onChange, invalid }) => (
                        <Input
                            id={id}
                            autoFocus
                            maxLength={40}
                            value={value}
                            onChange={(e) => onChange(e.target.value)}
                            aria-invalid={invalid}
                            placeholder="e.g. Terraform production"
                            data-attr="service-account-key-label"
                        />
                    )}
                </QuillSettingFormField>
                <QuillSettingFormField name="scopes" label="Scopes">
                    {() => (
                        <div className="flex flex-col gap-2">
                            <Text size="xs" render={<p className="m-0" />}>
                                Choose what this key can do. It cannot exceed the service account's permissions.
                            </Text>
                            <Select value={null} onValueChange={(preset) => preset && setScopePreset(preset)}>
                                <SelectTrigger aria-label="Scope preset" data-attr="service-account-key-preset">
                                    <SelectValue placeholder="Select preset" />
                                </SelectTrigger>
                                <SelectContent>
                                    {API_KEY_SCOPE_PRESETS.filter((preset) => !preset.isCloudOnly || isCloudOrDev).map(
                                        (preset) => (
                                            <SelectItem key={preset.value} value={preset.value}>
                                                {preset.label}
                                            </SelectItem>
                                        )
                                    )}
                                </SelectContent>
                            </Select>
                            {keyForm.scopes.includes('*') ? (
                                <div className="flex flex-col gap-2">
                                    <Text size="xs">This key has all API scopes. Only grant the scopes it needs.</Text>
                                    <div>
                                        <Button onClick={() => setKeyFormValue('scopes', [])}>Reset scopes</Button>
                                    </div>
                                </div>
                            ) : (
                                <>
                                    <Input
                                        type="search"
                                        placeholder="Search scopes"
                                        aria-label="Search scopes"
                                        value={scopeSearch}
                                        onChange={(e) => setScopeSearch(e.target.value)}
                                    />
                                    {scopeGroups.length === 0 ? (
                                        <Text size="xs">No scopes match your search.</Text>
                                    ) : (
                                        scopeGroups.map((group) => (
                                            <ScopeAccessGroup
                                                key={`${group.label}-${!!scopeSearch}`}
                                                group={group}
                                                defaultOpen={!!scopeSearch}
                                                onChangeRow={(key, level) => setScopeAccess([key], level)}
                                                onChangeGroup={setScopeAccess}
                                                dataAttrPrefix="service-account-key-scope"
                                            />
                                        ))
                                    )}
                                </>
                            )}
                        </div>
                    )}
                </QuillSettingFormField>
                <Collapsible>
                    <CollapsibleTrigger>{`Advanced options${advancedCount ? ` (${advancedCount} changed)` : ''}`}</CollapsibleTrigger>
                    <CollapsibleContent>
                        <div className="flex flex-col gap-4 pt-2">
                            <QuillSettingFormField name="description" label="Description (optional)">
                                {({ id, value, onChange }) => (
                                    <Textarea
                                        id={id}
                                        value={value ?? ''}
                                        onChange={(e) => onChange(e.target.value)}
                                        maxLength={1000}
                                        placeholder="What is this key used for?"
                                        data-attr="service-account-key-description"
                                    />
                                )}
                            </QuillSettingFormField>
                            <QuillSettingFormField name="expiration" label="Expiration">
                                {({ id, value, onChange }) => (
                                    <Select value={value} onValueChange={onChange}>
                                        <SelectTrigger id={id} data-attr="service-account-key-expiration">
                                            <SelectValue>
                                                {() =>
                                                    expirationOptions.find(
                                                        (option) => 'value' in option && option.value === value
                                                    )?.label
                                                }
                                            </SelectValue>
                                        </SelectTrigger>
                                        <SelectContent>
                                            {expirationOptions
                                                .filter((option) => 'value' in option)
                                                .map((option) => (
                                                    <SelectItem key={option.value} value={option.value}>
                                                        {option.label}
                                                    </SelectItem>
                                                ))}
                                        </SelectContent>
                                    </Select>
                                )}
                            </QuillSettingFormField>
                            <QuillSettingFormField name="scoped_teams" label="Restrict to projects">
                                {({ id, value, onChange }) => (
                                    <QuillScopeTargetCombobox
                                        id={id}
                                        value={(value ?? []).map(String)}
                                        onChange={(ids) => onChange(ids.map(Number))}
                                        options={(currentOrganization?.id === props.organizationId
                                            ? currentOrganization.teams
                                            : []
                                        ).map((team) => ({ value: String(team.id), label: team.name }))}
                                        placeholder="All accessible projects"
                                        emptyText="No matching projects"
                                        dataAttr="service-account-key-projects"
                                    />
                                )}
                            </QuillSettingFormField>
                            <Text size="xs" variant="muted">
                                Leave empty to allow all projects this account can access in this organization.
                                Selecting projects only restricts this key; it does not grant the account access.
                            </Text>
                        </div>
                    </CollapsibleContent>
                </Collapsible>
                {keyWriteError && (
                    <Text size="xs" role="alert">
                        {keyWriteError}
                    </Text>
                )}
            </fieldset>
        </Form>
    )
}
