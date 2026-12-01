import { useActions, useValues } from 'kea'

import { IconPlus } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSkeleton, LemonTable, LemonTag } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { IconKey } from 'lib/lemon-ui/icons'
import { organizationLogic } from 'scenes/organizationLogic'
import { TagList } from 'scenes/settings/user/TagList'
import { urls } from 'scenes/urls'

import type { ServiceAccountAPIKeyApi } from '~/generated/core/api.schemas'
import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'

import { ServiceAccountKeyActions } from './ServiceAccountKeyActions'
import { ServiceAccountKeyModal } from './ServiceAccountKeyModal'
import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'

export function ServiceAccountPage(props: ServiceAccountLogicProps): JSX.Element {
    const logic = serviceAccountLogic(props)
    const {
        account,
        accountLoading,
        accountLoadFailed,
        apiKeys,
        apiKeysLoading,
        keysLoadFailed,
        createKeyDisabledReason,
    } = useValues(logic)
    const { loadAccount, loadApiKeys, startKeyCreation } = useActions(logic)
    const { currentOrganization } = useValues(organizationLogic)
    return (
        <SceneContent className="pb-8">
            <SceneTitleSection
                name={account?.name ?? 'Service account'}
                resourceType={{ type: 'service_account', forceIcon: <IconKey /> }}
                forceBackTo={{
                    key: 'service-accounts',
                    name: 'Service accounts',
                    path: urls.settings('organization-service-accounts'),
                }}
            />
            <div className="space-y-4">
                {accountLoadFailed && !accountLoading ? (
                    <LemonBanner type="error" action={{ children: 'Retry', onClick: loadAccount }}>
                        Couldn't load this service account. It may no longer be available. Try again.
                    </LemonBanner>
                ) : account === null ? (
                    <LemonSkeleton className="h-16" />
                ) : (
                    <>
                        <div className="flex flex-wrap items-center gap-2">
                            <LemonTag type={account.is_active ? 'success' : 'default'}>
                                {account.is_active ? 'Active' : 'Disabled'}
                            </LemonTag>
                            <span className="text-muted">
                                Created <TZLabel time={account.created_at} />
                            </span>
                        </div>
                        <div className="flex flex-wrap items-center justify-between gap-2">
                            <h2 className="m-0">API keys</h2>
                            <LemonButton
                                type="primary"
                                icon={<IconPlus />}
                                onClick={startKeyCreation}
                                disabledReason={createKeyDisabledReason}
                                data-attr="service-account-key-create"
                            >
                                Create API key
                            </LemonButton>
                        </div>
                        <p>
                            Keys authenticate as this service account. Each key can limit its API scopes and project
                            access. Only masked values are shown.
                        </p>
                        {keysLoadFailed && !apiKeysLoading ? (
                            <LemonBanner type="error" action={{ children: 'Retry', onClick: loadApiKeys }}>
                                Couldn't load API keys. Try again.
                            </LemonBanner>
                        ) : apiKeys === null ? (
                            <LemonSkeleton className="h-32" />
                        ) : (
                            <LemonTable<ServiceAccountAPIKeyApi>
                                dataSource={apiKeys}
                                loading={apiKeysLoading}
                                rowKey="id"
                                pagination={{ pageSize: 20 }}
                                emptyState="This service account has no API keys."
                                columns={[
                                    {
                                        title: 'Key',
                                        key: 'label',
                                        render: (_, key) => (
                                            <div className="flex flex-col gap-1">
                                                <strong className="break-words">{key.label}</strong>
                                                <code>{key.mask_value}</code>
                                                <span className="text-muted text-xs">
                                                    Created <TZLabel time={key.created_at} />
                                                </span>
                                                <span className="text-muted text-xs">
                                                    {key.expires_at ? (
                                                        <>
                                                            Expires <TZLabel time={key.expires_at} />
                                                        </>
                                                    ) : (
                                                        'Never expires'
                                                    )}
                                                </span>
                                            </div>
                                        ),
                                    },
                                    {
                                        title: 'Scopes',
                                        key: 'scopes',
                                        render: (_, key) => (
                                            <TagList
                                                tags={[...key.scopes].sort(
                                                    (a, b) =>
                                                        Number(b.endsWith(':write')) - Number(a.endsWith(':write'))
                                                )}
                                            />
                                        ),
                                    },
                                    {
                                        title: 'Project access',
                                        key: 'project_access',
                                        render: (_, key) =>
                                            key.scoped_organizations?.length &&
                                            !key.scoped_organizations.includes(props.organizationId)
                                                ? 'No access to this organization'
                                                : key.scoped_teams?.length
                                                  ? key.scoped_teams
                                                        .map(
                                                            (id) =>
                                                                currentOrganization?.teams.find(
                                                                    (team) => team.id === id
                                                                )?.name ?? `Project ${id}`
                                                        )
                                                        .join(', ')
                                                  : 'No project restrictions',
                                    },
                                    {
                                        title: 'Last used',
                                        key: 'last_used_at',
                                        render: (_, key) =>
                                            key.last_used_at ? <TZLabel time={key.last_used_at} /> : 'Never',
                                    },
                                    {
                                        key: 'actions',
                                        width: 0,
                                        render: (_, key) => <ServiceAccountKeyActions {...props} apiKey={key} />,
                                    },
                                ]}
                            />
                        )}
                    </>
                )}
            </div>
            <ServiceAccountKeyModal {...props} />
        </SceneContent>
    )
}
