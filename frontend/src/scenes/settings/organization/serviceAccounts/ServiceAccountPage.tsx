import { useActions, useValues } from 'kea'

import { IconPlus } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonSkeleton, LemonTable, LemonTag, Tooltip } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { dayjs } from 'lib/dayjs'
import { Link } from 'lib/lemon-ui/Link'
import { detailedTime, humanFriendlyDetailedTime } from 'lib/utils/datetime'
import { organizationLogic } from 'scenes/organizationLogic'
import { isExpired } from 'scenes/settings/shared/apiKeyExpiration'
import { EXPIRY_DATE_FORMAT, EXPIRY_TIME_FORMAT } from 'scenes/settings/user/personalAPIKeysUtils'
import { ScopeGroupSummary } from 'scenes/settings/user/scopes/ScopeGroupSummary'
import { TagList } from 'scenes/settings/user/TagList'
import { urls } from 'scenes/urls'

import type { ServiceAccountAPIKeyApi } from '~/generated/core/api.schemas'
import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'

import { ServiceAccountKeyActions } from './ServiceAccountKeyActions'
import { ServiceAccountKeyModal } from './ServiceAccountKeyModal'
import { ServiceAccountLogicProps, serviceAccountLogic } from './serviceAccountLogic'
import { serviceAccountResourceType } from './serviceAccountResourceType'
import { accountStatusAction, confirmAccountStatusChange } from './serviceAccountStatus'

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
    const { loadAccount, loadAccountSuccess, loadApiKeys, startKeyCreation, startKeyEdit } = useActions(logic)
    const { currentOrganization } = useValues(organizationLogic)
    return (
        <SceneContent className="pb-8">
            <SceneTitleSection
                name={account?.name ?? 'Service account'}
                resourceType={serviceAccountResourceType(account)}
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
                            <LemonButton
                                type="secondary"
                                size="small"
                                className="ml-auto"
                                onClick={() =>
                                    confirmAccountStatusChange(props.organizationId, account, loadAccountSuccess)
                                }
                            >
                                {accountStatusAction(account)}
                            </LemonButton>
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
                                rowClassName={(key) =>
                                    !account.is_active || isExpired(key.expires_at) ? 'opacity-50' : ''
                                }
                                pagination={{ pageSize: 20 }}
                                nouns={['API key', 'API keys']}
                                emptyState="This service account has no API keys."
                                columns={[
                                    {
                                        title: 'Label',
                                        key: 'label',
                                        render: (_, key) => (
                                            <div className="flex flex-col">
                                                <Link
                                                    subtle
                                                    className="text-left font-semibold truncate"
                                                    data-attr="service-account-key-edit"
                                                    onClick={() => startKeyEdit(key)}
                                                >
                                                    {key.label}
                                                </Link>
                                                {key.description && (
                                                    <Tooltip title={key.description}>
                                                        <span className="text-muted text-xs truncate max-w-60">
                                                            {key.description}
                                                        </span>
                                                    </Tooltip>
                                                )}
                                            </div>
                                        ),
                                    },
                                    {
                                        title: 'Status',
                                        key: 'status',
                                        render: (_, key) =>
                                            isExpired(key.expires_at) ? (
                                                <LemonTag type="danger">Expired</LemonTag>
                                            ) : !account.is_active ? (
                                                <LemonTag type="default">Disabled</LemonTag>
                                            ) : (
                                                <LemonTag type="success">Active</LemonTag>
                                            ),
                                    },
                                    {
                                        title: 'Secret key',
                                        key: 'mask_value',
                                        render: (_, key) =>
                                            key.mask_value ? (
                                                <span className="font-mono ph-no-capture">{key.mask_value}</span>
                                            ) : (
                                                <span>No preview</span>
                                            ),
                                    },
                                    {
                                        title: 'Scopes',
                                        key: 'scopes',
                                        render: (_, key) =>
                                            key.scopes[0] === '*' ? (
                                                <LemonTag type="warning">All access</LemonTag>
                                            ) : (
                                                <TagList
                                                    tags={[...key.scopes].sort(
                                                        (a, b) =>
                                                            Number(b.endsWith(':write')) - Number(a.endsWith(':write'))
                                                    )}
                                                    tooltip={<ScopeGroupSummary scopes={key.scopes} />}
                                                    onMoreClick={() => startKeyEdit(key)}
                                                />
                                            ),
                                    },
                                    {
                                        title: 'Project access',
                                        key: 'project_access',
                                        render: (_, key) =>
                                            key.scoped_organizations?.length &&
                                            !key.scoped_organizations.includes(props.organizationId) ? (
                                                <LemonTag type="danger">No access</LemonTag>
                                            ) : key.scoped_teams?.length ? (
                                                <TagList
                                                    tags={key.scoped_teams.map(
                                                        (id) =>
                                                            currentOrganization?.teams.find((team) => team.id === id)
                                                                ?.name ?? `Project ${id}`
                                                    )}
                                                    onMoreClick={() => startKeyEdit(key)}
                                                />
                                            ) : (
                                                <LemonTag type="warning">All projects</LemonTag>
                                            ),
                                    },
                                    {
                                        title: 'Expires',
                                        key: 'expires_at',
                                        sorter: (a, b) => {
                                            if (!a.expires_at || !b.expires_at) {
                                                return Number(!a.expires_at) - Number(!b.expires_at)
                                            }
                                            return dayjs(a.expires_at).valueOf() - dayjs(b.expires_at).valueOf()
                                        },
                                        render: (_, key) =>
                                            key.expires_at ? (
                                                <TZLabel
                                                    time={key.expires_at}
                                                    formatDate={EXPIRY_DATE_FORMAT}
                                                    formatTime={EXPIRY_TIME_FORMAT}
                                                />
                                            ) : (
                                                <span className="text-secondary">Never</span>
                                            ),
                                    },
                                    {
                                        title: 'Last used',
                                        key: 'last_used_at',
                                        sorter: (a, b) =>
                                            (a.last_used_at ? dayjs(a.last_used_at).valueOf() : 0) -
                                            (b.last_used_at ? dayjs(b.last_used_at).valueOf() : 0),
                                        render: (_, key) => (
                                            <Tooltip title={detailedTime(key.last_used_at)}>
                                                {humanFriendlyDetailedTime(key.last_used_at, 'MMMM DD, YYYY', 'h A')}
                                            </Tooltip>
                                        ),
                                    },
                                    {
                                        title: 'Created',
                                        key: 'created_at',
                                        render: (_, key) => (
                                            <Tooltip title={detailedTime(key.created_at)}>
                                                {humanFriendlyDetailedTime(key.created_at)}
                                            </Tooltip>
                                        ),
                                    },
                                    {
                                        title: 'Last rolled',
                                        key: 'last_rolled_at',
                                        render: (_, key) => (
                                            <Tooltip title={detailedTime(key.last_rolled_at)}>
                                                {humanFriendlyDetailedTime(key.last_rolled_at, 'MMMM DD, YYYY', 'h A')}
                                            </Tooltip>
                                        ),
                                    },
                                    {
                                        key: 'actions',
                                        align: 'right',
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
