import { useActions, useValues } from 'kea'

import { LemonBadge, LemonButton, LemonModal, LemonSwitch } from '@posthog/lemon-ui'

import { AccessControlAction } from 'lib/components/AccessControlAction'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { clusteringConfigLogic } from './clusteringConfigLogic'
import { clusteringJobsLogic } from './clusteringJobsLogic'
import { DeletePatternConfigurationButton } from './DeletePatternConfigurationButton'
import { NewPatternConfigurationButton } from './NewPatternConfigurationButton'
import { PatternConfigurationEditor } from './PatternConfigurationEditor'

export function ClusteringJobsPanel(): JSX.Element {
    const { config, configLoading, dataProcessingAccepted, dataProcessingApprovalDisabledReason } =
        useValues(clusteringConfigLogic)
    const { setEnabled } = useActions(clusteringConfigLogic)
    const { isJobsPanelOpen, jobs, jobsLoading, editingJob } = useValues(clusteringJobsLogic)
    const { closeEditor, closeJobsPanel, setEditingJob, createJob, updateJob } = useActions(clusteringJobsLogic)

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
                    onCancel={closeEditor}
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
                                <DeletePatternConfigurationButton id={job.id} name={job.name} />
                            </div>
                        </div>
                    ))}

                    {jobs.length === 0 && !jobsLoading && (
                        <div className="text-center text-muted p-4">No pattern configurations yet.</div>
                    )}

                    <NewPatternConfigurationButton inPanel />
                </div>
            )}
        </LemonModal>
    )
}
