import { useActions } from 'kea'

import { IconTrash } from '@posthog/icons'
import { LemonButton, LemonDialog } from '@posthog/lemon-ui'

import { AccessControlAction } from 'lib/components/AccessControlAction'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { clusteringJobsLogic } from './clusteringJobsLogic'

export function DeletePatternConfigurationButton({ id, name }: { id: string; name: string }): JSX.Element {
    const { deleteJob } = useActions(clusteringJobsLogic)
    return (
        <AccessControlAction
            resourceType={AccessControlResourceType.AiObservabilityClusters}
            minAccessLevel={AccessControlLevel.Editor}
        >
            <LemonButton
                size="small"
                type="secondary"
                status="danger"
                icon={<IconTrash />}
                data-attr="llma-clustering-job-delete"
                onClick={() => {
                    LemonDialog.open({
                        title: 'Delete configuration?',
                        description: `Are you sure you want to delete "${name}"? This cannot be undone.`,
                        primaryButton: {
                            children: 'Delete',
                            type: 'primary',
                            status: 'danger',
                            onClick: () => deleteJob(id),
                        },
                        secondaryButton: {
                            children: 'Cancel',
                            type: 'secondary',
                        },
                    })
                }}
                aria-label="Delete configuration"
                tooltip="Delete configuration"
            />
        </AccessControlAction>
    )
}
