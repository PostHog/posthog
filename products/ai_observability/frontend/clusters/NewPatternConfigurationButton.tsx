import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'

import { IconPlus } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'

import { AccessControlAction } from 'lib/components/AccessControlAction'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { clusteringJobsLogic } from './clusteringJobsLogic'
import type { ClusteringTarget } from './types'

const MAX_CONFIGURATIONS_PER_PROJECT = 10

export function NewPatternConfigurationButton({
    scope,
    inPanel = false,
}: {
    scope?: ClusteringTarget
    inPanel?: boolean
}): JSX.Element {
    const { jobs, jobsLoading } = useValues(clusteringJobsLogic)
    const { openJobsPanel, setEditingJob } = useActions(clusteringJobsLogic)
    const limitMessage =
        jobs.length >= MAX_CONFIGURATIONS_PER_PROJECT
            ? `You've reached the limit of ${MAX_CONFIGURATIONS_PER_PROJECT} configurations for this project.`
            : undefined

    return (
        <>
            <AccessControlAction
                resourceType={AccessControlResourceType.AiObservabilityClusters}
                minAccessLevel={AccessControlLevel.Editor}
            >
                {({ disabledReason }) => (
                    <LemonButton
                        type="secondary"
                        size="small"
                        icon={<IconPlus />}
                        aria-label="New configuration"
                        data-attr="llma-clustering-job-add"
                        className={inPanel ? undefined : 'pattern-configuration-add'}
                        fullWidth={inPanel}
                        center
                        disabledReason={
                            disabledReason || limitMessage || (jobsLoading ? 'Loading configurations' : undefined)
                        }
                        onClick={() => {
                            posthog.capture('pattern configuration creation started')
                            const draft = scope ? { analysis_level: scope } : {}
                            if (inPanel) {
                                setEditingJob(draft)
                            } else {
                                openJobsPanel(draft)
                            }
                        }}
                    >
                        {inPanel ? 'New configuration' : 'Configuration'}
                    </LemonButton>
                )}
            </AccessControlAction>
            {limitMessage && (
                <span className="text-xs text-muted" role="status">
                    {limitMessage}
                </span>
            )}
        </>
    )
}
