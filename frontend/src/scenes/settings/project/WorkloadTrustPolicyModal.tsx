import { useActions, useValues } from 'kea'
import { Form } from 'kea-forms'

import { LemonButton, LemonInput, LemonModal, LemonSelect } from '@posthog/lemon-ui'

import { PayGateMini } from 'lib/components/PayGateMini/PayGateMini'
import { payGateMiniLogic } from 'lib/components/PayGateMini/payGateMiniLogic'
import { ScopeAccessRow } from 'lib/components/ScopeAccessRow/ScopeAccessRow'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { riskyScopeWarning } from 'lib/scopes'

import { AvailableFeature } from '~/types'

import { QuillWorkloadTrustPolicyModal } from './QuillWorkloadTrustPolicyModal'
import { WorkloadConditionRows } from './WorkloadConditionRows'
import { WorkloadProviderIcon } from './WorkloadProviderIcon'
import { WorkloadSetupSnippet } from './WorkloadSetupSnippet'
import { WorkloadSubjectFields } from './WorkloadSubjectFields'
import { workloadTrustPoliciesLogic } from './workloadTrustPoliciesLogic'

export function WorkloadTrustPolicyModal(): JSX.Element {
    const {
        editingPolicyId,
        editingPolicyChanged,
        isEditingPolicySubmitting,
        providers,
        scopeRows,
        scopeLevels,
        scopeSearchTerm,
        editingProvider,
        isCustomIssuer,
        issuerHelp,
        providerOptions,
        showingSetup,
    } = useValues(workloadTrustPoliciesLogic)
    const { setEditingPolicyId, submitEditingPolicy, setScopeLevel, setScopeSearchTerm } =
        useActions(workloadTrustPoliciesLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const { isGated } = useValues(payGateMiniLogic({ feature: AvailableFeature.CUSTOM_OIDC_ISSUERS }))
    const customIssuerGated = isCustomIssuer && isGated

    const isNew = editingPolicyId === 'new'
    const showConditions = !!editingProvider?.condition_claims.length || !!editingProvider?.free_condition_claims
    const close = (): void => setEditingPolicyId(null)
    const saveDisabledReason = customIssuerGated
        ? "Custom OIDC issuers aren't included in your plan"
        : !editingPolicyChanged
          ? 'No changes to save'
          : undefined
    const renderScopeRow = ({ key, label, disabledActions }: (typeof scopeRows)[number]): JSX.Element => (
        <ScopeAccessRow
            key={key}
            row={{
                key,
                label,
                value: scopeLevels[key] ?? 'none',
                warning: riskyScopeWarning(key, scopeLevels[key] ?? 'none', providers?.risky_scopes ?? {}),
                disabledReasons: {
                    read: disabledActions.includes('read') ? 'Not available for workload tokens' : undefined,
                    write: disabledActions.includes('write') ? 'Not available for workload tokens' : undefined,
                },
            }}
            onChange={setScopeLevel}
        />
    )

    if (todayRailNav) {
        return (
            <QuillWorkloadTrustPolicyModal
                isOpen={!!editingPolicyId}
                isNew={isNew}
                onClose={close}
                setup={
                    showingSetup && editingProvider?.setup_snippet && providers
                        ? { provider: editingProvider, jobSettings: providers.job_settings }
                        : null
                }
                hasUnsavedInput={editingPolicyChanged}
                saveDisabledReason={saveDisabledReason}
                isSubmitting={isEditingPolicySubmitting}
                onSubmit={submitEditingPolicy}
                providers={providerOptions}
                isCustomIssuer={isCustomIssuer}
                issuerHelp={issuerHelp}
                showConditions={showConditions}
                scopeSearchTerm={scopeSearchTerm}
                onScopeSearchTermChange={setScopeSearchTerm}
                scopeRows={scopeRows.map(renderScopeRow)}
            />
        )
    }

    if (showingSetup && editingProvider?.setup_snippet && providers) {
        return (
            <LemonModal
                title="Set up the workload"
                isOpen={!!editingPolicyId}
                onClose={close}
                width="40rem"
                footer={
                    <LemonButton type="primary" onClick={close} data-attr="workload-trust-policy-setup-done">
                        Done
                    </LemonButton>
                }
            >
                <WorkloadSetupSnippet provider={editingProvider} jobSettings={providers.job_settings} />
            </LemonModal>
        )
    }

    const policyFields = (
        <>
            {isCustomIssuer ? (
                <LemonField name="issuer" label="Issuer URL" help={issuerHelp}>
                    <LemonInput placeholder="https://auth.example.com" data-attr="workload-trust-policy-issuer" />
                </LemonField>
            ) : null}
            <WorkloadSubjectFields />
            {showConditions ? (
                <LemonField
                    name="conditions"
                    label={isCustomIssuer ? 'Required claims' : 'Which runs can get a token'}
                    help="A token matches only when it meets every condition."
                >
                    {() => <WorkloadConditionRows />}
                </LemonField>
            ) : null}
            <LemonField name="name" label="Name">
                <LemonInput placeholder="Production deploys" maxLength={200} />
            </LemonField>
            <LemonField
                name="scopes"
                label="Scopes"
                help="Every token from this policy gets these scopes. Scopes that would let a token outlive itself aren't available."
            >
                {() => (
                    <div className="w-full">
                        <LemonInput
                            type="search"
                            placeholder="Search scopes"
                            value={scopeSearchTerm}
                            onChange={setScopeSearchTerm}
                            className="mb-2"
                            size="small"
                        />
                        <div className="max-h-[40vh] overflow-y-auto deprecated-space-y-2">
                            {scopeRows.length === 0 ? (
                                <div className="text-secondary text-sm py-2">No scopes match your search.</div>
                            ) : (
                                scopeRows.map(renderScopeRow)
                            )}
                        </div>
                    </div>
                )}
            </LemonField>
        </>
    )

    return (
        <Form logic={workloadTrustPoliciesLogic} formKey="editingPolicy">
            <LemonModal
                title={isNew ? 'Add trusted workload' : 'Edit trusted workload'}
                isOpen={!!editingPolicyId}
                onClose={close}
                width="40rem"
                hasUnsavedInput={editingPolicyChanged}
                footer={
                    <>
                        <LemonButton type="secondary" onClick={close}>
                            Cancel
                        </LemonButton>
                        <LemonButton
                            type="primary"
                            htmlType="submit"
                            loading={isEditingPolicySubmitting}
                            disabledReason={saveDisabledReason}
                            onClick={submitEditingPolicy}
                            data-attr="workload-trust-policy-save"
                        >
                            {isNew ? 'Add trusted workload' : 'Save'}
                        </LemonButton>
                    </>
                }
            >
                <div className="deprecated-space-y-4">
                    <LemonField name="provider" label="Provider">
                        <LemonSelect
                            fullWidth
                            disabledReason={isNew ? undefined : "A policy's provider can't change"}
                            options={providerOptions.map((provider) => ({
                                value: provider.key,
                                label: provider.name,
                                icon: <WorkloadProviderIcon providerKey={provider.key} />,
                                'data-attr': `workload-trust-policy-provider-${provider.key}`,
                            }))}
                            data-attr="workload-trust-policy-provider"
                        />
                    </LemonField>
                    {isCustomIssuer ? (
                        <PayGateMini
                            feature={AvailableFeature.CUSTOM_OIDC_ISSUERS}
                            featureDetail="workload-trust-policy"
                            className="deprecated-space-y-4"
                        >
                            {policyFields}
                        </PayGateMini>
                    ) : (
                        policyFields
                    )}
                </div>
            </LemonModal>
        </Form>
    )
}
