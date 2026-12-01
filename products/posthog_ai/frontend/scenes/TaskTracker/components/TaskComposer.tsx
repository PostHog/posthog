import { useActions, useMountedLogic, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useMemo, useRef, useState } from 'react'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { AIConsentPopoverWrapper } from 'scenes/settings/organization/AIConsentPopoverWrapper'
import { urls } from 'scenes/urls'

import { Composer } from 'products/posthog_ai/frontend/api/composer'
import { useThreadSkin } from 'products/posthog_ai/frontend/api/logics'
import {
    DEFAULT_SUGGESTIONS_DATA,
    type SuggestionItem,
    Suggestions,
    Welcome,
} from 'products/posthog_ai/frontend/api/primitives'
import { modelCatalogueLogic } from 'products/posthog_ai/frontend/logics/modelCatalogueLogic'
import { taskRunDefaultsLogic } from 'products/posthog_ai/frontend/logics/taskRunDefaultsLogic'
import {
    getRuntimeAdapterForModel,
    pickerModels,
    resolveEffortForModel,
} from 'products/posthog_ai/frontend/utils/composerModels'
import {
    cycleMode,
    getDefaultModeForRuntimeAdapter,
    getModesForRuntimeAdapter,
    type PermissionMode,
    resolveModeForRuntimeAdapter,
} from 'products/posthog_ai/frontend/utils/composerModes'
import { RuntimeAdapterEnumApi } from 'products/tasks/frontend/generated/api.schemas'

import { AttachedContextChips } from '../../../components/composer/AttachedContextChips'
import { AttachedContextPicker } from '../../../components/composer/AttachedContextPicker'
import { ComposerAttachmentChips } from '../../../components/composer/ComposerAttachmentChips'
import { ComposerAttachments, useComposerAttachmentPaste } from '../../../components/composer/ComposerAttachments'
import { ComposerBillingIndicator } from '../../../components/composer/ComposerBillingIndicator'
import { ComposerCodexBillingIndicator } from '../../../components/composer/ComposerCodexBillingIndicator'
import { ComposerCodexBillingPickers } from '../../../components/composer/ComposerCodexBillingPickers'
import { ComposerDataAccessIndicator } from '../../../components/composer/ComposerDataAccessIndicator'
import {
    ComposerModelEffortPickers,
    type ComposerModelEffortPickersProps,
} from '../../../components/composer/ComposerModelEffortPickers'
import { ComposerModePicker } from '../../../components/composer/ComposerModePicker'
import { ComposerModeShortcut } from '../../../components/composer/ComposerModeShortcut'
import { useDebouncedDraft } from '../../../components/composer/useDebouncedDraft'
import { OnboardingReplayButton } from '../../../components/onboarding/OnboardingReplayButton'
import { QuillAttachedContextChips } from '../../../components/quill/QuillAttachedContextChips'
import { QuillAttachedContextPicker } from '../../../components/quill/QuillAttachedContextPicker'
import { QuillComposerLayout } from '../../../components/quill/QuillComposerLayout'
import { QuillComposerSendButton } from '../../../components/quill/QuillComposerSendButton'
import { QuillOnboardingReplayButton } from '../../../components/quill/QuillOnboardingReplayButton'
import { taskTrackerSceneLogic } from '../taskTrackerSceneLogic'
import { QuillRepositoryChip } from './QuillRepositoryChip'
import { RepositorySelector } from './RepositorySelector'
import { TaskComposerAddMenu } from './TaskComposerAddMenu'
import { TaskComposerEnvironmentSelect } from './TaskComposerEnvironmentSelect'

export interface TaskComposerProps {
    /** `inline` drops the welcome header and the full-height centering, for a composer placed inside a host page. */
    variant?: 'page' | 'inline'
    /** A host bumps this number to move focus to the input, for example when the user asks for a new session. */
    focusRequest?: number
    /** Focus the input on mount. A host page that is not mainly a composer turns it off and uses `focusRequest`. */
    autoFocus?: boolean
    prefillRequest?: ComposerPrefillRequest | null
    /** Blocks sending and explains why, for example when the instance cannot run the agent. */
    disabledReason?: string
}

export interface ComposerPrefillRequest {
    prompt: string
    mode?: PermissionMode
}

export function TaskComposer({
    variant = 'page',
    focusRequest = 0,
    autoFocus = true,
    prefillRequest,
    disabledReason,
}: TaskComposerProps): JSX.Element {
    const inline = variant === 'inline'
    const {
        submitNewTask,
        setNewTaskData,
        pickPermissionMode,
        setActiveSuggestionGroup,
        applySuggestion,
        applyPrefill,
        clearConsentBlock,
        requestRepository,
        removeRepository,
        toggleDefaultRepository,
        setComposerFocused,
    } = useActions(taskTrackerSceneLogic)
    const {
        newTaskData,
        isSubmittingTask,
        activeSuggestionGroup,
        displayHeadline,
        effectiveComposerOverride: composerOverride,
        consentBlocked,
        displayModel,
        defaultModel,
        displayEffort,
        isDefaultSelection,
        isDefaultRepository,
        // Permission modes belong to the harness, so they follow the model actually shown — the
        // server-resolved default's own runtime when nothing is picked, the pick's otherwise.
        composerAdapter,
        seedChips,
    } = useValues(taskTrackerSceneLogic)
    const { catalogue } = useValues(modelCatalogueLogic)
    const offeredModels = useMemo(() => pickerModels(catalogue, displayModel), [catalogue, displayModel])
    const { myConfigLoading } = useValues(taskRunDefaultsLogic)

    // The bound instance's key — 'scene' on `/ai` and `/tasks`, the panel key when embedded. The onboarding
    // takeover is keyed the same way, so a starter prompt chosen on replay reaches this composer.
    const panelId = useMountedLogic(taskTrackerSceneLogic).props.panelId
    // Matches the key `taskTrackerSceneLogic` connects the attachments logic under, so the files this
    // composer stages are the ones its submit uploads.
    const attachmentsKey = panelId ?? 'scene'
    const onPaste = useComposerAttachmentPaste(attachmentsKey)

    // Buffer the description locally and debounce the write to kea so each keystroke is a cheap, isolated
    // re-render instead of a store dispatch. `Composer.Root` already blocks send on an empty `draft.value`
    // internally, so there's no need to pass a `disabledReason` derived from the logic's debounced value.
    const draft = useDebouncedDraft(newTaskData.description, (value) => setNewTaskData({ description: value }))

    const textAreaRef = useRef<HTMLTextAreaElement>(null)
    // The whole input frame is the drop target, so a file dropped anywhere on it attaches.
    const frameRef = useRef<HTMLLabelElement>(null)
    const groupRef = useRef<HTMLDivElement>(null)
    const skin = useThreadSkin()
    const showSuggestions = skin === 'lemon' && !composerOverride?.hideSuggestions
    const repositoryEnabled = !composerOverride?.hideRepositorySelector
    const [repositoryRequested, setRepositoryRequested] = useState(false)
    const showRepositoryChip = repositoryEnabled && (repositoryRequested || !!newTaskData.repositoryConfig.repository)
    const showModePicker =
        skin === 'lemon' ||
        !!newTaskData.repositoryConfig.repository ||
        resolveModeForRuntimeAdapter(composerAdapter, newTaskData.permissionMode) !==
            getDefaultModeForRuntimeAdapter(composerAdapter)
    const [contextPickerOpen, setContextPickerOpen] = useState(false)

    useEffect(() => {
        if (focusRequest > 0) {
            textAreaRef.current?.focus()
        }
    }, [focusRequest])

    useEffect(() => () => setComposerFocused(false), [setComposerFocused])

    const handleSelectSuggestion = (item: SuggestionItem): void => {
        applySuggestion(item)
        if (item.requiresUserInput) {
            textAreaRef.current?.focus()
        }
    }

    const appliedPrefill = useRef<ComposerPrefillRequest | null>(null)
    useEffect(() => {
        if (!prefillRequest || prefillRequest === appliedPrefill.current) {
            return
        }
        appliedPrefill.current = prefillRequest
        applyPrefill(prefillRequest.prompt, prefillRequest.mode)
        textAreaRef.current?.focus()
    }, [prefillRequest, applyPrefill])

    const field = (
        <Composer.Field onFocus={() => setComposerFocused(true)} onBlur={() => setComposerFocused(false)}>
            <Composer.Placeholder>
                {composerOverride?.placeholder ??
                    (skin === 'quill' ? 'What do you want to work on?' : 'Describe the task in detail…')}
            </Composer.Placeholder>
            <Composer.Textarea autoFocus={autoFocus} onPaste={onPaste} data-attr="task-composer-input" />
        </Composer.Field>
    )
    const modePicker = (
        <ComposerModePicker
            modes={getModesForRuntimeAdapter(composerAdapter)}
            selectedMode={newTaskData.permissionMode}
            onModeChange={pickPermissionMode}
        />
    )
    const codexBillingEnabled = useFeatureFlag('PHAI_SANDBOX_MODE')
    const modelPickerProps: ComposerModelEffortPickersProps = {
        models: offeredModels,
        selectedModel: displayModel,
        defaultModel,
        isDefaultModelLoading: myConfigLoading,
        selectedEffort: displayEffort,
        isDefaultSelection,
        onModelChange: (model) =>
            setNewTaskData({
                model,
                reasoningEffort: resolveEffortForModel(catalogue, newTaskData.reasoningEffort, model),
                // Clamp the mode too, not just the effort: leaving a Claude-only mode selected against a Codex
                // model would show one permission ceiling and send a broader one.
                permissionMode: resolveModeForRuntimeAdapter(
                    getRuntimeAdapterForModel(catalogue, model),
                    newTaskData.permissionMode
                ),
            }),
        onEffortChange: (reasoningEffort) => setNewTaskData({ reasoningEffort }),
        // Clearing both pins is what hands the choice back to the resolved default — submit then omits the
        // triple entirely.
        onResetToDefault: () => setNewTaskData({ model: null, reasoningEffort: null }),
        onOpenDefaultSettings: () =>
            router.actions.push(urls.settings('environment-task-agents', 'task-agent-my-preference')),
    }
    const modelPicker = codexBillingEnabled ? (
        <ComposerCodexBillingPickers {...modelPickerProps} />
    ) : (
        <ComposerModelEffortPickers {...modelPickerProps} />
    )
    const withConsent = (sendButton: JSX.Element): JSX.Element => (
        <AIConsentPopoverWrapper
            placement="bottom-end"
            showArrow
            ignoreDismissal
            hidden={!consentBlocked}
            onApprove={() => submitNewTask()}
            onDismiss={() => clearConsentBlock()}
        >
            {sendButton}
        </AIConsentPopoverWrapper>
    )

    return (
        <div
            className={
                inline
                    ? 'flex flex-col'
                    : '@container/task-composer flex flex-col h-full min-h-0 items-center justify-center overflow-y-auto p-4'
            }
        >
            <div
                className={inline ? 'w-full flex flex-col gap-4' : 'w-full max-w-2xl flex flex-col items-center gap-4'}
            >
                {!inline && skin === 'lemon' && (
                    <Welcome headline={displayHeadline} subheadline={composerOverride?.subheadline}>
                        {/* Temporary migration affordance — delete with the rest of the onboarding takeover
                            once everyone is on the new PostHog AI. */}
                        {!composerOverride?.hideOnboardingReplay && <OnboardingReplayButton panelId={panelId} />}
                    </Welcome>
                )}

                <Suggestions.Root
                    activeGroup={activeSuggestionGroup}
                    onActiveGroupChange={setActiveSuggestionGroup}
                    onSelectSuggestion={handleSelectSuggestion}
                    onNavigate={(url) => router.actions.push(url)}
                >
                    {/* Repo/branch picker sits 8px above the input it configures. */}
                    <div className="w-full flex flex-col gap-2">
                        {skin === 'lemon' && repositoryEnabled && (
                            <RepositorySelector
                                value={newTaskData.repositoryConfig}
                                onChange={(config) => setNewTaskData({ repositoryConfig: config })}
                            />
                        )}
                        {showModePicker && (
                            <ComposerModeShortcut
                                onCycle={() =>
                                    pickPermissionMode(cycleMode(composerAdapter, newTaskData.permissionMode))
                                }
                            />
                        )}
                        <Composer.Root
                            value={draft.value}
                            onChange={draft.onChange}
                            onSubmit={() => draft.submit(submitNewTask)}
                            loading={isSubmittingTask}
                            disabledReason={disabledReason}
                            textAreaRef={textAreaRef}
                        >
                            {skin === 'quill' ? (
                                <QuillComposerLayout
                                    groupRef={groupRef}
                                    textAreaRef={textAreaRef}
                                    chips={
                                        <>
                                            {showRepositoryChip && (
                                                <QuillRepositoryChip
                                                    value={newTaskData.repositoryConfig}
                                                    autoOpen={repositoryRequested}
                                                    onChange={(config) => {
                                                        if (
                                                            config.integrationId !==
                                                            newTaskData.repositoryConfig.integrationId
                                                        ) {
                                                            setRepositoryRequested(true)
                                                        } else if (!config.repository) {
                                                            setRepositoryRequested(false)
                                                        }
                                                        setNewTaskData({ repositoryConfig: config })
                                                    }}
                                                    onRemove={() => {
                                                        setRepositoryRequested(false)
                                                        removeRepository()
                                                    }}
                                                    isDefault={isDefaultRepository}
                                                    onToggleDefault={toggleDefaultRepository}
                                                />
                                            )}
                                            <QuillAttachedContextChips seedChips={seedChips} />
                                            <ComposerAttachmentChips attachmentsKey={attachmentsKey} />
                                        </>
                                    }
                                    field={field}
                                    send={withConsent(<QuillComposerSendButton data-attr="task-composer-send" />)}
                                    controls={
                                        <>
                                            <TaskComposerAddMenu
                                                attachmentsKey={attachmentsKey}
                                                dropTargetRef={groupRef}
                                                onAddContext={() => setContextPickerOpen(true)}
                                                onAddRepository={
                                                    repositoryEnabled && !showRepositoryChip
                                                        ? () => {
                                                              setRepositoryRequested(true)
                                                              requestRepository()
                                                          }
                                                        : undefined
                                                }
                                            />
                                            <QuillAttachedContextPicker
                                                open={contextPickerOpen}
                                                onOpenChange={setContextPickerOpen}
                                                anchor={groupRef}
                                            />
                                            {repositoryEnabled && <TaskComposerEnvironmentSelect />}
                                            {modelPicker}
                                            {showModePicker && modePicker}
                                        </>
                                    }
                                    meta={
                                        <>
                                            {!inline && !composerOverride?.hideOnboardingReplay && (
                                                <QuillOnboardingReplayButton
                                                    panelId={panelId}
                                                    className="hidden @4xl/task-composer:inline-flex"
                                                />
                                            )}
                                            <ComposerDataAccessIndicator />
                                            {codexBillingEnabled && composerAdapter === RuntimeAdapterEnumApi.Codex ? (
                                                <ComposerCodexBillingIndicator />
                                            ) : (
                                                <ComposerBillingIndicator ownPlan={false} />
                                            )}
                                        </>
                                    }
                                />
                            ) : (
                                <Composer.Frame ref={frameRef}>
                                    <Composer.Header className="flex flex-wrap items-center gap-2 empty:hidden">
                                        <AttachedContextChips seedChips={seedChips} />
                                        <ComposerAttachmentChips attachmentsKey={attachmentsKey} />
                                    </Composer.Header>
                                    {field}
                                    <Composer.Footer className="flex flex-wrap items-center gap-1 pl-2">
                                        <ComposerAttachments attachmentsKey={attachmentsKey} dropTargetRef={frameRef} />
                                        <AttachedContextPicker />
                                        {modelPicker}
                                        {modePicker}
                                        <ComposerDataAccessIndicator />
                                    </Composer.Footer>
                                </Composer.Frame>
                            )}
                            {/* Open-group state is shared with the side panel; a group left open there would list generic prompts here. */}
                            {showSuggestions && <Suggestions.Dropdown />}
                            {skin === 'lemon' && withConsent(<Composer.Submit data-attr="task-composer-send" />)}
                        </Composer.Root>
                    </div>
                    {showSuggestions && <Suggestions.Buttons data={DEFAULT_SUGGESTIONS_DATA} />}{' '}
                </Suggestions.Root>
            </div>
        </div>
    )
}
