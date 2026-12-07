import clsx from 'clsx'
import { BindLogic, useValues } from 'kea'
import { router } from 'kea-router'
import { useMemo } from 'react'

import { SpinnerOverlay } from '@posthog/lemon-ui'

import { ActivityLog } from 'lib/components/ActivityLog/ActivityLog'
import { NotFound } from 'lib/components/NotFound'
import { useDebouncedValue } from 'lib/hooks/useDebouncedValue'
import { LemonTab, LemonTabs } from 'lib/lemon-ui/LemonTabs'
import { useAttachedLogic } from 'lib/logic/scenes/useAttachedLogic'
import { EmailPreviewScopeContext } from 'scenes/hog-functions/email-templater/preview/EmailPreviewScopeContext'
import { AI_FIRST_COMPOSER_OVERRIDE } from 'scenes/max/aiFirstCreate/aiFirstMode'
import { sceneAgentPanelLogic } from 'scenes/max/sceneAgentPanelLogic'
import { useSceneAgentPanel } from 'scenes/max/useSceneAgentPanel'
import { SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { ProductKey } from '~/queries/schema/schema-general'
import { ActivityScope } from '~/types'

import { SOURCE_PREFILL_PARAM } from '../Broadcasts/broadcastAudiencePrefill'
import { DRAFT_SOURCE_PARAM } from '../MessageAudience/aiEmailDraft'
import { ATTEMPT_PREFILL_PARAM, parseAttemptPrefill } from '../MessageAudience/messageAudienceAttempts'
import { EMAIL_PREFILL_PARAM } from '../MessageAudience/messageDrafts'
import { batchWorkflowJobsLogic } from './batchWorkflowJobsLogic'
import { MESSAGE_TEMPLATE_PREFILL_PARAM } from './emailTemplateWorkflowPrefill'
import { WorkflowImportNotesBanner } from './import/WorkflowImportNotesBanner'
import { NewWorkflowAgent } from './NewWorkflowAgent'
import { newWorkflowLogic } from './newWorkflowLogic'
import { WorkflowBatchOverview } from './overview/WorkflowBatchOverview'
import { WorkflowOverview } from './overview/WorkflowOverview'
import { WorkflowSuggestions } from './suggestions/WorkflowSuggestions'
import { workflowSuggestionsAvailabilityLogic } from './suggestions/workflowSuggestionsAvailabilityLogic'
import { WorkflowSuggestionsNotice } from './suggestions/WorkflowSuggestionsNotice'
import { WorkflowSuggestionsTabLabel } from './suggestions/WorkflowSuggestionsTabLabel'
import { Workflow } from './Workflow'
import {
    EMAIL_EDITOR_AGENT_HEADLINES,
    NEW_WORKFLOW_AGENT_HEADLINES,
    WORKFLOW_AGENT_HEADLINES,
    buildNewWorkflowComposerContext,
    buildWorkflowAgentContext,
    isEditingEmailAction,
} from './workflowAgentContext'
import { WorkflowAiEmailDraftStatus } from './WorkflowAiEmailDraftStatus'
import { WorkflowAssets } from './WorkflowAssets'
import { WorkflowBroadcastMoveBanner } from './WorkflowBroadcastMoveBanner'
import { WorkflowEditorVisitTracker } from './WorkflowEditorVisitTracker'
import { WorkflowEmailPauseBanner } from './WorkflowEmailPauseBanner'
import { WorkflowInvocations } from './WorkflowInvocations'
import { WorkflowLogicProps, workflowLogic } from './workflowLogic'
import { WorkflowMetrics } from './WorkflowMetrics'
import { WorkflowRevisions } from './WorkflowRevisions'
import { WorkflowSandboxSenderBanner } from './WorkflowSandboxSenderBanner'
import { WorkflowSceneHeader } from './WorkflowSceneHeader'
import { WorkflowSceneLogicProps, WorkflowTab, workflowSceneLogic } from './workflowSceneLogic'
import { TRIGGER_PREFILL_PARAM } from './workflowTriggerPrefill'
import { WorkflowViewOnlyBanner } from './WorkflowViewOnlyBanner'

export const scene: SceneExport<WorkflowSceneLogicProps> = {
    component: WorkflowScene,
    logic: workflowSceneLogic,
    paramsToProps: ({ params: { id, tab } }) => ({
        id: id || 'new',
        tab: tab || 'workflow',
    }),
    productKey: ProductKey.WORKFLOWS,
}

export interface WorkflowSceneProps extends WorkflowSceneLogicProps {
    /** Replaces the tab navigation, for a host that shows the workflow inside its own page. */
    onTabChange?: (tab: WorkflowTab) => void
}

export function WorkflowScene(props: WorkflowSceneProps): JSX.Element {
    const workflowSceneProps: WorkflowSceneLogicProps = {
        id: props.id || 'new',
        tab: props.tab || 'workflow',
    }
    const sceneLogic = workflowSceneLogic(workflowSceneProps)
    const { currentTab } = useValues(sceneLogic)
    const { searchParams } = useValues(router)
    const templateId = searchParams.templateId as string | undefined
    const editTemplateId = searchParams.editTemplateId as string | undefined
    const rawTriggerPrefill = searchParams[TRIGGER_PREFILL_PARAM]
    const triggerPrefill =
        rawTriggerPrefill && typeof rawTriggerPrefill !== 'string'
            ? JSON.stringify(rawTriggerPrefill)
            : rawTriggerPrefill
    const entrySource = searchParams[SOURCE_PREFILL_PARAM]
    const rawEmailPrefill = searchParams[EMAIL_PREFILL_PARAM]
    const emailPrefill =
        rawEmailPrefill && typeof rawEmailPrefill !== 'string' ? JSON.stringify(rawEmailPrefill) : rawEmailPrefill
    const messageTemplateId = searchParams[MESSAGE_TEMPLATE_PREFILL_PARAM]
    const rawDraftSource = searchParams[DRAFT_SOURCE_PARAM]
    const draftSource =
        rawDraftSource && typeof rawDraftSource !== 'string' ? JSON.stringify(rawDraftSource) : rawDraftSource
    const workflowProps: WorkflowLogicProps = {
        id: workflowSceneProps.id,
        templateId,
        editTemplateId,
        triggerPrefill,
        emailPrefill,
        messageTemplateId: typeof messageTemplateId === 'string' ? messageTemplateId : undefined,
        draftSource,
        entrySource: typeof entrySource === 'string' ? entrySource : undefined,
        entryAttemptId: parseAttemptPrefill(searchParams[ATTEMPT_PREFILL_PARAM]),
    }

    const batchJobsLogic = batchWorkflowJobsLogic({ id: workflowSceneProps.id })

    const logic = workflowLogic(workflowProps)
    // The save/auto-save indicators moved into the WorkflowStatusBar; the scene only needs the
    // workflow itself (for the agent context) and the load state.
    const { workflow, workflowLoading, originalWorkflow, hogFunctionTemplatesById } = useValues(logic)

    // Attach child logics to the scene logic so they persist across tab switches
    useAttachedLogic(batchJobsLogic, sceneLogic)
    useAttachedLogic(logic, sceneLogic)

    // Debounced so per-keystroke edits don't re-serialize the whole graph into the agent context.
    // The id is debounced with the workflow as one value so a navigation between workflows can never
    // pair one workflow's ref with the other's editor state during the debounce window.
    const debouncedAgentSource = useDebouncedValue(
        useMemo(() => ({ workflow, id: workflowSceneProps.id ?? 'new' }), [workflow, workflowSceneProps.id]),
        500
    )
    const { suggestionsAvailable } = useValues(workflowSuggestionsAvailabilityLogic)
    const isSavedWorkflow = !!props.id && props.id !== 'new'
    const { sceneIntegrationEnabled } = useValues(sceneAgentPanelLogic)
    const { aiComposerAvailable } = useValues(newWorkflowLogic)
    // Deep links that carry a starting point, and the escape hatch, land in the editor instead (see `aiComposerAvailable`).
    const showAiComposer = workflowSceneProps.id === 'new' && aiComposerAvailable
    // The email takeover reflects its state into the URL (?editor=email beside the step's ?node=);
    // while it is open the panel's framing follows the email being edited, not the graph. Both
    // swaps update the same provider registrations in place, so they keep their first-registered
    // priority in the panel's first-writer-wins registries. Validated against the workflow's
    // actions, since a lingering param must not flip the framing on a workflow without that email.
    const editingEmail = isEditingEmailAction(workflow, searchParams)
    const editingEmailActionId: string | null = editingEmail ? ((searchParams.node as string) ?? null) : null
    // Serializing the whole graph is real work on large workflows, so skip building the context
    // entirely for users the integration flag hasn't reached.
    const agentContextItems = useMemo(
        () =>
            showAiComposer
                ? buildNewWorkflowComposerContext()
                : sceneIntegrationEnabled
                  ? buildWorkflowAgentContext(
                        debouncedAgentSource.workflow,
                        debouncedAgentSource.id,
                        hogFunctionTemplatesById,
                        editingEmailActionId
                    )
                  : null,
        [showAiComposer, sceneIntegrationEnabled, debouncedAgentSource, hogFunctionTemplatesById, editingEmailActionId]
    )
    useSceneAgentPanel({
        sceneKey: 'workflow',
        contextItems: agentContextItems,
        headlines: showAiComposer
            ? NEW_WORKFLOW_AGENT_HEADLINES
            : editingEmail
              ? EMAIL_EDITOR_AGENT_HEADLINES
              : WORKFLOW_AGENT_HEADLINES,
        composer: showAiComposer ? AI_FIRST_COMPOSER_OVERRIDE : undefined,
        active: !!originalWorkflow || workflowSceneProps.id === 'new',
        // The composer is the page while drafting; the panel opens itself once the draft exists.
        autoOpen: !showAiComposer,
    })

    if (showAiComposer) {
        return (
            <SceneContent className="h-full flex flex-col grow" data-attr="workflow-scene">
                <NewWorkflowAgent />
            </SceneContent>
        )
    }

    if (!originalWorkflow && workflowLoading) {
        return <SpinnerOverlay sceneLevel />
    }

    if (!originalWorkflow) {
        return <NotFound object="workflow" />
    }

    const tabs: (LemonTab<WorkflowTab> | null)[] = [
        originalWorkflow.status === 'active'
            ? {
                  label: 'Overview',
                  key: 'overview',
                  content:
                      originalWorkflow.trigger?.type === 'batch' ? (
                          <WorkflowBatchOverview id={workflowSceneProps.id!} />
                      ) : (
                          <WorkflowOverview id={workflowSceneProps.id!} />
                      ),
              }
            : null,
        {
            label: 'Workflow',
            key: 'workflow',
            content: <Workflow {...workflowProps} />,
        },

        {
            // Runtime view backed by hog_invocation_results, matching the hog function scene.
            // Old /logs deep links (and batchWorkflowJobsLogic) redirect here via workflowSceneLogic.
            label: 'Invocations',
            key: 'invocations',
            content: <WorkflowInvocations id={workflowSceneProps.id!} />,
        },
        {
            label: 'Metrics',
            key: 'metrics',
            /**
             * If we're rendering tabs, props.id is guaranteed to be
             * defined and not "new" (see return statement below)
             */
            content: <WorkflowMetrics id={workflowSceneProps.id!} />,
        },
        suggestionsAvailable
            ? {
                  label: <WorkflowSuggestionsTabLabel id={workflowSceneProps.id!} />,
                  key: 'self-driving',
                  content: <WorkflowSuggestions id={workflowSceneProps.id!} />,
              }
            : null,
        {
            label: 'Assets',
            key: 'assets',
            /**
             * If we're rendering tabs, props.id is guaranteed to be
             * defined and not "new" (see return statement below)
             */
            content: <WorkflowAssets id={workflowSceneProps.id!} />,
        },
        {
            label: 'History',
            key: 'history',
            /**
             * If we're rendering tabs, props.id is guaranteed to be
             * defined and not "new" (see return statement below)
             */
            content: (
                <div className="flex flex-col gap-6">
                    <WorkflowRevisions id={workflowSceneProps.id!} />
                    <div className="flex flex-col gap-2">
                        <h3 className="mb-0">Activity</h3>
                        <ActivityLog id={workflowSceneProps.id!} scope={ActivityScope.HOG_FLOW} />
                    </div>
                </div>
            ),
        },
    ]

    // A deep link to a tab the flag hides would leave LemonTabs with no active tab and a blank page.
    const activeTab = tabs.some((tab) => tab?.key === currentTab) ? currentTab : 'workflow'
    const showsBuilder = !editTemplateId && (!isSavedWorkflow || activeTab === 'workflow')

    return (
        <SceneContent className="h-full flex flex-col grow" data-attr="workflow-scene">
            <BindLogic logic={workflowLogic} props={workflowProps}>
                <EmailPreviewScopeContext.Provider value={`workflow-${props.id ?? 'new'}`}>
                    {showsBuilder && <WorkflowEditorVisitTracker {...workflowProps} />}
                    <WorkflowSceneHeader {...props} />
                    <WorkflowEmailPauseBanner />
                    {isSavedWorkflow && <WorkflowSandboxSenderBanner id={props.id!} />}
                    {isSavedWorkflow && <WorkflowViewOnlyBanner id={props.id!} />}
                    {isSavedWorkflow && <WorkflowImportNotesBanner id={props.id!} />}
                    {isSavedWorkflow && <WorkflowBroadcastMoveBanner id={props.id!} />}
                    {!isSavedWorkflow && <WorkflowAiEmailDraftStatus {...workflowProps} />}
                    {suggestionsAvailable && isSavedWorkflow && <WorkflowSuggestionsNotice id={props.id!} />}
                    {/* Only show Logs and Metrics tabs if the workflow has already been created */}
                    {!props.id || props.id === 'new' ? (
                        <Workflow {...workflowProps} />
                    ) : (
                        <LemonTabs
                            activeKey={activeTab}
                            onChange={(tab) =>
                                props.onTabChange
                                    ? props.onTabChange(tab)
                                    : router.actions.push(urls.workflow(props.id ?? 'new', tab))
                            }
                            tabs={tabs}
                            sceneInset
                            className={clsx({
                                'flex min-h-0 flex-1 flex-col [&>div]:flex [&>div]:min-h-0 [&>div]:flex-1 [&>div]:flex-col':
                                    activeTab === 'workflow',
                            })}
                        />
                    )}
                </EmailPreviewScopeContext.Provider>
            </BindLogic>
        </SceneContent>
    )
}
