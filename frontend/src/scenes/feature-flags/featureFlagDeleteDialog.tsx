import { LemonDialog } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'
import { LemonInputSelect } from 'lib/lemon-ui/LemonInputSelect/LemonInputSelect'
import { Link } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { FeatureFlagType } from '~/types'

import { canRestoreFeatureFlag } from 'products/feature_flags/frontend/featureFlagConfigFormat'

import { DependentFlag } from './featureFlagLogic'

interface FeatureFlagDeleteBlocker {
    kind: string
    name: string
    url?: string
}

export function getFeatureFlagDeleteBlockers(
    featureFlag: Partial<FeatureFlagType>,
    dependentFlags: DependentFlag[] = []
): FeatureFlagDeleteBlocker[] {
    const blockers: FeatureFlagDeleteBlocker[] = []
    for (const feature of featureFlag.features || []) {
        blockers.push({
            kind: 'Early access feature',
            name: feature.name,
            url: urls.earlyAccessFeature(feature.id),
        })
    }
    for (const experiment of featureFlag.experiment_set_metadata || []) {
        if (experiment.is_running) {
            blockers.push({ kind: 'Running experiment', name: experiment.name, url: urls.experiment(experiment.id) })
        }
    }
    for (const survey of featureFlag.surveys || []) {
        blockers.push({ kind: 'Survey', name: survey.name, url: urls.survey(survey.id) })
    }
    if (featureFlag.is_used_in_replay_settings) {
        blockers.push({
            kind: 'Session replay',
            name: 'Recording conditions in replay settings',
            url: urls.settings('project-replay'),
        })
    }
    for (const flag of dependentFlags) {
        blockers.push({
            kind: 'Feature flag',
            name: flag.name || flag.key,
            url: urls.featureFlag(flag.id),
        })
    }
    return blockers
}

export interface DeleteReplicasOption {
    /** The projects whose replicas still sync from this flag. */
    replicas: { project_id: number; project_name: string }[]
    onDeleteWithReplicas: (projectIds: number[]) => void
}

/**
 * Opens the delete confirmation dialog for a feature flag. If linked resources block deletion,
 * shows what's blocking it — with direct links — instead of the confirmation.
 */
export function openFeatureFlagDeleteDialog(
    featureFlag: Partial<FeatureFlagType>,
    onDelete: () => void,
    dependentFlags: DependentFlag[] = [],
    deleteReplicas?: DeleteReplicasOption
): void {
    const blockers = getFeatureFlagDeleteBlockers(featureFlag, dependentFlags)

    if (blockers.length > 0) {
        LemonDialog.open({
            title: "This feature flag can't be deleted yet",
            description: (
                <div className="deprecated-space-y-2">
                    <div>
                        <code>{featureFlag.key}</code> is still in use. Unlink or delete the following before deleting
                        this flag:
                    </div>
                    <ul className="list-disc pl-5">
                        {blockers.map((blocker, index) => (
                            <li key={index}>
                                {blocker.kind}:{' '}
                                {blocker.url ? (
                                    <Link to={blocker.url}>{blocker.name || 'Untitled'}</Link>
                                ) : (
                                    blocker.name
                                )}
                            </li>
                        ))}
                    </ul>
                </div>
            ),
            primaryButton: {
                children: 'Close',
                type: 'secondary',
                size: 'small',
            },
        })
        return
    }

    const restoreNote = canRestoreFeatureFlag(featureFlag.filters)
        ? ''
        : " Deleting turns the flag off, and it can't be restored yet."

    if (deleteReplicas && deleteReplicas.replicas.length > 0) {
        openSourceDeleteDialog(featureFlag, onDelete, deleteReplicas, restoreNote)
        return
    }

    const replicaNote = featureFlag.replica_of
        ? ` This project then stops receiving changes from "${featureFlag.replica_of.flag_key}" in ${featureFlag.replica_of.project_name}.`
        : ''

    LemonDialog.open({
        title: 'Delete feature flag?',
        description: `Are you sure you want to delete "${featureFlag.key}"?${restoreNote}${replicaNote}`,
        primaryButton: {
            children: 'Delete',
            status: 'danger',
            onClick: onDelete,
            size: 'small',
        },
        secondaryButton: {
            children: 'Cancel',
            type: 'tertiary',
            size: 'small',
        },
    })
}

function openSourceDeleteDialog(
    featureFlag: Partial<FeatureFlagType>,
    onDelete: () => void,
    { replicas, onDeleteWithReplicas }: DeleteReplicasOption,
    restoreNote: string
): void {
    LemonDialog.openForm({
        title: 'Delete feature flag?',
        description: `"${featureFlag.key}" replicates to other projects.${restoreNote} Choose the projects where its replica is deleted too. The replicas you leave become normal flags there.`,
        initialValues: { projectIds: [] as string[] },
        content: (
            <LemonField name="projectIds" label="Also delete in">
                <LemonInputSelect
                    mode="multiple"
                    options={replicas.map((replica) => ({
                        key: String(replica.project_id),
                        label: replica.project_name,
                    }))}
                    placeholder="Only this project"
                    data-attr="feature-flag-delete-replicas-select"
                />
            </LemonField>
        ),
        primaryButtonProps: { children: 'Delete', status: 'danger' },
        onSubmit: ({ projectIds }) => {
            const ids = (projectIds as string[]).map(Number)
            if (ids.length === 0) {
                onDelete()
            } else {
                onDeleteWithReplicas(ids)
            }
        },
    })
}
