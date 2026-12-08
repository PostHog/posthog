import { useActions, useValues } from 'kea'

import { IconPlus } from '@posthog/icons'
import { LemonButton, LemonInput, LemonSelect } from '@posthog/lemon-ui'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonField } from 'lib/lemon-ui/LemonField'

import { QuillWorkloadServiceAccountField } from './QuillWorkloadServiceAccountField'
import {
    NEW_SERVICE_ACCOUNT,
    NO_SERVICE_ACCOUNT,
    NO_SERVICE_ACCOUNT_LABEL,
    workloadTrustPoliciesLogic,
} from './workloadTrustPoliciesLogic'

export function WorkloadServiceAccountField(): JSX.Element {
    const { serviceAccounts, serviceAccountsLoading, newServiceAccountName } = useValues(workloadTrustPoliciesLogic)
    const { setNewServiceAccountName, createServiceAccount } = useActions(workloadTrustPoliciesLogic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')

    const accounts = (serviceAccounts ?? []).map((account) => ({ value: account.id, label: account.name }))
    const creating = newServiceAccountName !== null
    const name = newServiceAccountName ?? ''
    const createDisabledReason = !name.trim() ? 'Enter a name for the service account' : undefined
    const help = creating
        ? 'Creates a service account in this organization. Tokens from this policy act as it, with its access to the project.'
        : 'Tokens from this policy act as this service account, with its access to the project. With none, they act as the oldest owner of the organization.'
    const create = (): void => {
        if (!createDisabledReason && !serviceAccountsLoading) {
            createServiceAccount()
        }
    }

    if (todayRailNav) {
        return (
            <QuillWorkloadServiceAccountField
                accounts={accounts}
                creating={creating}
                name={name}
                onNameChange={setNewServiceAccountName}
                onStartCreating={() => setNewServiceAccountName('')}
                onCancelCreating={() => setNewServiceAccountName(null)}
                onCreate={create}
                loading={serviceAccountsLoading}
                createDisabledReason={createDisabledReason}
                help={help}
            />
        )
    }

    return (
        <LemonField name="service_account_id" label="Service account" help={help}>
            {({ value, onChange }) =>
                creating ? (
                    <div className="flex flex-wrap gap-2 w-full">
                        <LemonInput
                            className="flex-1 min-w-40"
                            placeholder="Deploys"
                            value={name}
                            onChange={setNewServiceAccountName}
                            onPressEnter={create}
                            maxLength={150}
                            autoFocus
                            data-attr="workload-trust-policy-new-service-account-name"
                        />
                        <LemonButton
                            type="secondary"
                            onClick={create}
                            loading={serviceAccountsLoading}
                            disabledReason={createDisabledReason}
                            data-attr="workload-trust-policy-create-service-account"
                        >
                            Create
                        </LemonButton>
                        <LemonButton type="tertiary" onClick={() => setNewServiceAccountName(null)}>
                            Cancel
                        </LemonButton>
                    </div>
                ) : (
                    <LemonSelect
                        fullWidth
                        value={value ?? NO_SERVICE_ACCOUNT}
                        onChange={(next) =>
                            next === NEW_SERVICE_ACCOUNT
                                ? setNewServiceAccountName('')
                                : onChange(next === NO_SERVICE_ACCOUNT ? null : next)
                        }
                        options={[
                            { options: [{ value: NO_SERVICE_ACCOUNT, label: NO_SERVICE_ACCOUNT_LABEL }] },
                            { options: accounts },
                            {
                                options: [
                                    {
                                        value: NEW_SERVICE_ACCOUNT,
                                        label: 'Create a service account',
                                        icon: <IconPlus />,
                                    },
                                ],
                            },
                        ]}
                        loading={serviceAccountsLoading}
                        placeholder="Choose a service account"
                        data-attr="workload-trust-policy-service-account"
                    />
                )
            }
        </LemonField>
    )
}
