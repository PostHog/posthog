import { useActions, useValues } from 'kea'
import posthog from 'posthog-js'

import { IconPlus, IconTrash } from '@posthog/icons'
import { LemonBadge, LemonButton, LemonDialog, LemonModal, LemonSwitch } from '@posthog/lemon-ui'

import { AccessControlAction } from 'lib/components/AccessControlAction'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { clusteringConfigLogic } from './clusteringConfigLogic'
import { clusteringJobsLogic } from './clusteringJobsLogic'
import { PatternConfigurationEditor } from './PatternConfigurationEditor'

// Per-team cap. Must stay in sync with MAX_JOBS_PER_TEAM in
// products/ai_observability/backend/api/clustering_job.py — the backend enforces
// the real limit and returns 400 past it; this only drives the "Add job" disable
// state.
const MAX_JOBS = 10

export function ClusteringJobsPanel(): JSX.Element {
    const { config, configLoading, dataProcessingAccepted, dataProcessingApprovalDisabledReason } =
        useValues(clusteringConfigLogic)
    const { setEnabled } = useActions(clusteringConfigLogic)
    const { isJobsPanelOpen, jobs, jobsLoading, editingJob } = useValues(clusteringJobsLogic)
    const { closeJobsPanel, setEditingJob, createJob, updateJob, deleteJob } = useActions(clusteringJobsLogic)

    return (
        <LemonModal
            isOpen={isJobsPanelOpen}
            onClose={closeJobsPanel}
            title={editingJob ? (editingJob.id ? 'Edit configuration' : 'New configuration') : 'Pattern configurations'}
            width={600}
        >
            {!editingJob && (
                <div className="flex items-center justify-between gap-3 mb-4 border-b pb-4">
                    <div>
                        <div className="font-semibold">Patterns for this project</div>
                        <div className="text-muted text-xs">
                            Turning this off stops future runs. Existing results stay available.
                        </div>
                    </div>
                    <AccessControlAction
                        resourceType={AccessControlResourceType.AiObservabilityClusters}
                        minAccessLevel={AccessControlLevel.Editor}
                    >
                        <LemonSwitch
                            checked={config.enabled}
                            onChange={setEnabled}
                            loading={configLoading}
                            disabledReason={
                                !config.enabled && !dataProcessingAccepted
                                    ? dataProcessingApprovalDisabledReason
                                    : undefined
                            }
                            label={config.enabled ? 'Enabled' : 'Disabled'}
                            data-attr="clusters-enabled-switch"
                        />
                    </AccessControlAction>
                </div>
            )}
            {editingJob ? (
                <PatternConfigurationEditor
                    job={editingJob}
                    saving={jobsLoading}
                    onCancel={() => setEditingJob(null)}
                    onSave={(data) => {
                        if (editingJob.id) {
                            updateJob({ ...data, id: editingJob.id })
                        } else {
                            createJob(data)
                        }
                    }}
                />
            ) : (
                <div className="space-y-3">
                    {jobs.map((job) => (
                        <div
                            key={job.id}
                            className="flex items-center justify-between border rounded p-3 hover:bg-surface-secondary transition-colors"
                        >
                            <div className="flex items-center gap-2 min-w-0">
                                <span className="font-medium truncate">{job.name}</span>
                                <LemonBadge.Number count={job.event_filters?.length ?? 0} />
                                <LemonBadge
                                    content={job.analysis_level === 'generation' ? 'Gen' : 'Trace'}
                                    size="small"
                                />
                                {!job.enabled && <span className="text-xs text-muted">Disabled</span>}
                            </div>
                            <div className="flex items-center gap-1">
                                <AccessControlAction
                                    resourceType={AccessControlResourceType.AiObservabilityClusters}
                                    minAccessLevel={AccessControlLevel.Editor}
                                >
                                    <LemonButton
                                        size="small"
                                        type="secondary"
                                        data-attr="llma-clustering-job-edit"
                                        onClick={() => setEditingJob(job)}
                                    >
                                        Edit
                                    </LemonButton>
                                </AccessControlAction>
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
                                                description: `Are you sure you want to delete "${job.name}"? This cannot be undone.`,
                                                primaryButton: {
                                                    children: 'Delete',
                                                    type: 'primary',
                                                    status: 'danger',
                                                    onClick: () => deleteJob(job.id),
                                                },
                                                secondaryButton: {
                                                    children: 'Cancel',
                                                    type: 'secondary',
                                                },
                                            })
                                        }}
                                        tooltip="Delete configuration"
                                    />
                                </AccessControlAction>
                            </div>
                        </div>
                    ))}

                    {jobs.length === 0 && !jobsLoading && (
                        <div className="text-center text-muted p-4">No pattern configurations yet.</div>
                    )}

                    <AccessControlAction
                        resourceType={AccessControlResourceType.AiObservabilityClusters}
                        minAccessLevel={AccessControlLevel.Editor}
                    >
                        {({ disabledReason: accessDisabledReason }) => (
                            <LemonButton
                                type="secondary"
                                icon={<IconPlus />}
                                data-attr="llma-clustering-job-add"
                                onClick={() => {
                                    posthog.capture('pattern configuration creation started')
                                    setEditingJob({})
                                }}
                                disabledReason={
                                    jobs.length >= MAX_JOBS
                                        ? `Maximum of ${MAX_JOBS} configurations`
                                        : accessDisabledReason
                                }
                                fullWidth
                                center
                            >
                                New configuration
                            </LemonButton>
                        )}
                    </AccessControlAction>
                </div>
            )}
        </LemonModal>
    )
}
