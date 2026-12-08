import { useValues } from 'kea'
import { useId, useRef, useState } from 'react'

import { IconSparkles } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonTextArea } from '@posthog/lemon-ui'

import { LemonLabel } from 'lib/lemon-ui/LemonLabel'
import { uuid } from 'lib/utils/dom'
import { openAiPrompt } from 'lib/utils/openAiPrompt'

import { widgetRequestErrorMessage } from '../NotebookNodeGeneratedWidget/notebookNodeGeneratedWidgetLogic'
import { NOTEBOOK_APP_MODEL } from '../NotebookNodeGeneratedWidget/widgetModels'
import type { NotebookCanvasGenerationAttempt } from './improveNotebookCanvas'
import { notebookAppWidgetLogic, type NotebookAppWidgetLogicProps } from './notebookAppWidgetLogic'

function CanvasPromptStatus({
    widget,
    children,
}: {
    widget: NotebookAppWidgetLogicProps
    children: (hasApp: boolean) => JSX.Element
}): JSX.Element {
    const { status } = useValues(notebookAppWidgetLogic(widget))
    return children(!!status?.current_version_id)
}

export function NotebookCanvasPrompt({
    hasApp,
    widget,
    improveWidget,
    agentDisabledReason,
    disabledReason,
    openAgent,
    requestRevision,
}: {
    hasApp: boolean
    widget?: NotebookAppWidgetLogicProps
    improveWidget?: (prompt: string, attempt: NotebookCanvasGenerationAttempt) => Promise<void>
    agentDisabledReason?: string
    disabledReason?: string
    openAgent: () => void
    requestRevision?: string
}): JSX.Element {
    const [prompt, setPrompt] = useState('')
    const [sending, setSending] = useState<'widget' | 'agent' | null>(null)
    const [error, setError] = useState<string | null>(null)
    const attempt = useRef<(NotebookCanvasGenerationAttempt & { prompt: string; revision?: string }) | null>(null)
    const id = useId()
    async function submit(target: 'widget' | 'agent'): Promise<void> {
        const request = prompt.trim()
        if (sending || disabledReason || !request || (target === 'agent' && agentDisabledReason)) {
            return
        }
        setSending(target)
        setError(null)
        try {
            if (target === 'widget' && improveWidget) {
                if (attempt.current?.prompt !== request || attempt.current.revision !== requestRevision) {
                    attempt.current = { prompt: request, revision: requestRevision, id: uuid() }
                }
                await improveWidget(request, attempt.current)
                attempt.current = null
            } else {
                openAgent()
                if (!(await openAiPrompt(request, { target: 'sidepanel', model: NOTEBOOK_APP_MODEL }))) {
                    return
                }
            }
            setPrompt('')
        } catch (error) {
            setError(widgetRequestErrorMessage(error))
        } finally {
            setSending(null)
        }
    }
    const renderPrompt = (hasApp: boolean): JSX.Element => (
        <section className="mb-4 border rounded p-3" aria-label="Canvas instructions">
            <LemonLabel htmlFor={id}>{hasApp ? 'Ask AI to change this app' : 'Build an app with AI'}</LemonLabel>
            <div className="flex flex-col gap-2 mt-1">
                <LemonTextArea
                    id={id}
                    className="w-full ph-no-capture"
                    placeholder={hasApp ? 'What would you like to change?' : 'Describe the app you want to build…'}
                    value={prompt}
                    onChange={setPrompt}
                    onPressCmdEnter={() => void submit(improveWidget ? 'widget' : 'agent')}
                    minRows={2}
                    maxLength={20000}
                    disabled={!!sending}
                />
                <div className="flex flex-wrap gap-2">
                    {improveWidget && (
                        <LemonButton
                            type="primary"
                            size="small"
                            icon={<IconSparkles />}
                            loading={sending === 'widget'}
                            disabledReason={
                                disabledReason || (!prompt.trim() ? 'Describe your app or a design change.' : undefined)
                            }
                            onClick={() => void submit('widget')}
                        >
                            Generate or improve app
                        </LemonButton>
                    )}
                    <LemonButton
                        type="secondary"
                        size="small"
                        icon={<IconSparkles />}
                        loading={sending === 'agent'}
                        disabledReason={
                            disabledReason ||
                            agentDisabledReason ||
                            (!prompt.trim() ? 'Enter a request first.' : undefined)
                        }
                        onClick={() => void submit('agent')}
                        data-attr="notebook-canvas-send-prompt"
                    >
                        {improveWidget ? 'Ask AI about notebook data' : 'Send to AI'}
                    </LemonButton>
                </div>
            </div>
            {improveWidget && (
                <p className="text-secondary text-xs mt-1 mb-0">
                    App design changes use PostHog AI credits. Ask the notebook agent to change queries or variables.
                </p>
            )}
            {error && (
                <LemonBanner type="error" className="mt-2">
                    {error}
                </LemonBanner>
            )}
        </section>
    )
    return widget ? <CanvasPromptStatus widget={widget}>{renderPrompt}</CanvasPromptStatus> : renderPrompt(hasApp)
}
