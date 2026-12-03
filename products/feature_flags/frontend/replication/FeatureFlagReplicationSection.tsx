import { useActions, useValues } from 'kea'

import { LemonButton, LemonDialog, LemonSkeleton, LemonTag, Link } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { IconSync } from 'lib/lemon-ui/icons'
import { LemonInputSelect } from 'lib/lemon-ui/LemonInputSelect/LemonInputSelect'
import { FeatureFlagLogicProps } from 'scenes/feature-flags/featureFlagLogic'
import { urls } from 'scenes/urls'

import type { FeatureFlagReplicationTargetApi } from 'products/feature_flags/frontend/generated/api.schemas'

import { FeatureFlagReplicatedParts } from './FeatureFlagReplicatedParts'
import { featureFlagReplicationLogic } from './featureFlagReplicationLogic'
import { FeatureFlagTakeOverModal } from './FeatureFlagTakeOverModal'

const STATUS_TAG: Record<
    FeatureFlagReplicationTargetApi['status'],
    { label: string; type: 'success' | 'default' | 'danger' | 'warning' }
> = {
    synced: { label: 'Synced', type: 'success' },
    pending: { label: 'Syncing', type: 'default' },
    failed: { label: 'Failed', type: 'danger' },
    detached: { label: 'Detached', type: 'warning' },
}

export function FeatureFlagReplicationSection({ id }: FeatureFlagLogicProps): JSX.Element | null {
    const logic = featureFlagReplicationLogic({ id })
    const {
        featureFlag,
        links,
        sourceLink,
        availableTargets,
        replication,
        replicatedProjectIds,
        pendingTakeOverLoading,
        syncResultLoading,
    } = useValues(logic)
    const { saveTargets, syncNow, replicateAgain } = useActions(logic)

    if (typeof featureFlag.id !== 'number' || featureFlag.replica_of) {
        return null
    }
    if (links === null) {
        return <LemonSkeleton className="h-10 mb-4" />
    }

    const settingsLink = (
        <Link to={urls.settings('environment-feature-flags', 'feature-flag-replication')}>project settings</Link>
    )

    if (sourceLink) {
        return (
            <p className="text-secondary mb-4">
                This project receives flags from {sourceLink.source_project?.name ?? 'another project'}, so its flags
                don't replicate to other projects.
            </p>
        )
    }
    if (availableTargets.length === 0) {
        return (
            <p className="text-secondary mb-4">
                To keep this flag in sync in other projects, link those projects in the {settingsLink}.
            </p>
        )
    }

    const projectName = (projectId: number): string =>
        availableTargets.find((target) => target.id === projectId)?.name ?? `Project ${projectId}`

    const onChange = (values: string[]): void => {
        const projectIds = values.map(Number)
        const removed = replicatedProjectIds.filter((projectId) => !projectIds.includes(projectId))
        if (removed.length === 0) {
            saveTargets(projectIds)
            return
        }
        LemonDialog.open({
            title: `Stop replicating to ${removed.map(projectName).join(', ')}?`,
            description:
                'The flag stays in those projects as a normal flag. Later changes here no longer reach it, and nothing is deleted.',
            primaryButton: {
                children: 'Stop replicating',
                status: 'danger',
                onClick: () => saveTargets(projectIds),
                'data-attr': 'feature-flag-replication-remove-confirm',
            },
            secondaryButton: { children: 'Cancel' },
        })
    }

    return (
        <div className="flex flex-col gap-2 mb-4 max-w-200">
            <h3 className="mb-0">Replicate to</h3>
            <p className="text-secondary m-0">
                The name, the key and the variants replicate. Each project keeps its own on/off state and the rollout of
                each condition. A new replica starts off, and a new condition arrives at 0%.
            </p>
            <LemonInputSelect
                mode="multiple"
                value={replicatedProjectIds.map(String)}
                options={availableTargets.map((target) => ({ key: String(target.id), label: target.name }))}
                onChange={onChange}
                placeholder="Choose linked projects"
                loading={pendingTakeOverLoading}
                disabledReason={
                    !featureFlag.can_edit
                        ? "You don't have edit access to this flag"
                        : pendingTakeOverLoading
                          ? 'Saving…'
                          : undefined
                }
                data-attr="feature-flag-replication-targets"
            />
            {replication.length > 0 && (
                <ul className="flex flex-col gap-1 m-0 p-0 list-none">
                    {replication.map((target) => (
                        <li key={target.project_id} className="flex flex-wrap items-center gap-2">
                            {target.replica_flag_id ? (
                                <Link to={urls.project(target.project_id, urls.featureFlag(target.replica_flag_id))}>
                                    {target.project_name}
                                </Link>
                            ) : (
                                <span>{target.project_name}</span>
                            )}
                            <LemonTag type={STATUS_TAG[target.status].type}>{STATUS_TAG[target.status].label}</LemonTag>
                            {target.last_error && <span className="text-danger text-sm">{target.last_error}</span>}
                            {target.status === 'detached' && (
                                <>
                                    <span className="text-secondary text-sm">
                                        {target.detached_by ? `${target.detached_by} edited it there` : 'Edited there'}
                                        {target.detached_at ? ' ' : ''}
                                        {target.detached_at && <TZLabel time={target.detached_at} />}
                                    </span>
                                    <LemonButton
                                        size="xsmall"
                                        type="secondary"
                                        onClick={() => replicateAgain(target.project_id)}
                                        loading={syncResultLoading}
                                        disabledReason={
                                            !featureFlag.can_edit
                                                ? "You don't have edit access to this flag"
                                                : undefined
                                        }
                                        data-attr="feature-flag-replication-replicate-again"
                                    >
                                        Replicate again
                                    </LemonButton>
                                </>
                            )}
                        </li>
                    ))}
                </ul>
            )}
            {replication.length > 0 && <FeatureFlagReplicatedParts id={id} />}
            {replication.some((target) => target.status !== 'detached') && (
                <div>
                    <LemonButton
                        type="secondary"
                        size="small"
                        icon={<IconSync />}
                        onClick={syncNow}
                        loading={syncResultLoading}
                        disabledReason={!featureFlag.can_edit ? "You don't have edit access to this flag" : undefined}
                        data-attr="feature-flag-replication-sync-now"
                    >
                        Sync now
                    </LemonButton>
                </div>
            )}
            <FeatureFlagTakeOverModal id={id} />
        </div>
    )
}
