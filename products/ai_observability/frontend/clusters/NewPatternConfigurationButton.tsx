import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'

import { IconPlus } from '@posthog/icons'
import { LemonButton } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { AccessControlAction } from 'lib/components/AccessControlAction'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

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
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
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
                {({ disabledReason }) => {
                    const props = {
                        'aria-label': 'New configuration',
                        'data-attr': 'llma-clustering-job-add',
                        disabledReason:
                            disabledReason || limitMessage || (jobsLoading ? 'Loading configurations' : undefined),
                        onClick: () => {
                            posthog.capture('pattern configuration creation started')
                            const draft = scope ? { analysis_level: scope } : {}
                            if (inPanel) {
                                setEditingJob(draft)
                            } else {
                                openJobsPanel(draft)
                            }
                        },
                    }
                    if (!inPanel && todayRailNav) {
                        return (
                            <Button size="xs" variant="secondary" className="pattern-configuration-add" {...props}>
                                <IconPlus />
                                Configuration
                            </Button>
                        )
                    }
                    return (
                        <LemonButton
                            type={inPanel ? 'secondary' : 'tertiary'}
                            size={inPanel ? 'small' : 'xxsmall'}
                            icon={<IconPlus />}
                            className={inPanel ? undefined : 'pattern-configuration-add'}
                            fullWidth={inPanel}
                            center
                            {...props}
                        >
                            {inPanel ? 'New configuration' : 'Configuration'}
                        </LemonButton>
                    )
                }}
            </AccessControlAction>
            {limitMessage && (
                <span className="text-xs text-muted" role="status">
                    {limitMessage}
                </span>
            )}
        </>
    )
}
