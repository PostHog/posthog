import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'

import { LemonBanner, LemonCollapse, LemonInput, LemonInputSelect, LemonSelect, LemonTextArea } from '@posthog/lemon-ui'

import { ScopeAccessGroup } from 'lib/components/ScopeAccessRow/ScopeAccessGroup'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { preflightLogic } from 'lib/logic/preflightLogic'
import { API_KEY_SCOPE_PRESETS } from 'lib/scopes'
import { organizationLogic } from 'scenes/organizationLogic'
import { keyExpirationOptions } from 'scenes/settings/user/personalAPIKeysUtils'

import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'

export function ServiceAccountKeyForm(props: ServiceAccountLogicProps): JSX.Element {
    const logic = serviceAccountLogic(props)
    const { keyForm, keyFormErrors, isKeyFormSubmitting, keyWriteError, scopeSearch, scopeGroups, selectedKey } =
        useValues(logic)
    const { setScopeSearch, setScopeAccess, setScopePreset, setKeyFormValue } = useActions(logic)
    const { currentOrganization } = useValues(organizationLogic)
    const { isCloudOrDev } = useValues(preflightLogic)
    const expirationOptions = keyExpirationOptions(selectedKey?.expires_at ?? null)
    const advancedCount =
        Number(keyForm.expiration !== 'never') + Number(!!keyForm.scoped_teams?.length) + Number(!!keyForm.description)

    return (
        <Form logic={serviceAccountLogic} props={props} formKey="keyForm" enableFormOnSubmit>
            <fieldset disabled={isKeyFormSubmitting} className="space-y-4 border-0 p-0 m-0 min-w-0">
                <LemonField name="label" label="Label">
                    <LemonInput
                        autoFocus
                        maxLength={40}
                        placeholder="e.g. Terraform production"
                        data-attr="service-account-key-label"
                    />
                </LemonField>
                <LemonField name="scopes" label="Scopes">
                    {() => (
                        <div className="space-y-2">
                            {keyFormErrors.scopes && (
                                <div role="alert" className="text-danger">
                                    {keyFormErrors.scopes[0]}
                                </div>
                            )}
                            <p>Choose what this key can do. It cannot exceed the service account's permissions.</p>
                            <LemonSelect
                                placeholder="Select preset"
                                value={null}
                                options={API_KEY_SCOPE_PRESETS.filter((preset) => !preset.isCloudOnly || isCloudOrDev)}
                                onChange={(preset) => preset && setScopePreset(preset)}
                                data-attr="service-account-key-preset"
                            />
                            {keyForm.scopes.includes('*') ? (
                                <LemonBanner
                                    type="warning"
                                    action={{ children: 'Reset scopes', onClick: () => setKeyFormValue('scopes', []) }}
                                >
                                    This key has all API scopes. Only grant the scopes it needs.
                                </LemonBanner>
                            ) : (
                                <>
                                    <LemonInput
                                        type="search"
                                        placeholder="Search scopes"
                                        aria-label="Search scopes"
                                        value={scopeSearch}
                                        onChange={setScopeSearch}
                                    />
                                    {scopeGroups.length === 0 ? (
                                        <p>No scopes match your search.</p>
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
                </LemonField>
                <LemonCollapse
                    panels={[
                        {
                            key: 'advanced',
                            header: `Advanced options${advancedCount ? ` (${advancedCount} changed)` : ''}`,
                            content: (
                                <div className="space-y-4">
                                    <LemonField name="description" label="Description (optional)">
                                        <LemonTextArea
                                            maxLength={1000}
                                            placeholder="What is this key used for?"
                                            data-attr="service-account-key-description"
                                        />
                                    </LemonField>
                                    <LemonField name="expiration" label="Expiration">
                                        <LemonSelect
                                            options={expirationOptions}
                                            data-attr="service-account-key-expiration"
                                        />
                                    </LemonField>
                                    <LemonField name="scoped_teams" label="Restrict to projects">
                                        {({ value, onChange }) => (
                                            <LemonInputSelect
                                                mode="multiple"
                                                value={(value ?? []).map(String)}
                                                onChange={(ids) => onChange(ids.map(Number))}
                                                options={(currentOrganization?.id === props.organizationId
                                                    ? currentOrganization.teams
                                                    : []
                                                ).map((team) => ({ key: String(team.id), label: team.name }))}
                                                placeholder="All accessible projects"
                                                data-attr="service-account-key-projects"
                                            />
                                        )}
                                    </LemonField>
                                    <p className="text-muted text-xs">
                                        Leave empty to allow all projects this account can access in this organization.
                                        Selecting projects only restricts this key; it does not grant the account
                                        access.
                                    </p>
                                </div>
                            ),
                        },
                    ]}
                />
                {keyWriteError && <LemonBanner type="error">{keyWriteError}</LemonBanner>}
            </fieldset>
        </Form>
    )
}
