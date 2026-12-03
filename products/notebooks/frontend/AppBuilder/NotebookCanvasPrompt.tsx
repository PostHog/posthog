import { useActions, useValues } from 'kea'
import { useId } from 'react'

import { IconSparkles } from '@posthog/icons'
import { LemonBanner, LemonButton, LemonTextArea } from '@posthog/lemon-ui'

import { LemonLabel } from 'lib/lemon-ui/LemonLabel'

import { notebookAppWidgetLogic, type NotebookAppWidgetLogicProps } from './notebookAppWidgetLogic'
import { notebookCanvasPromptLogic, type NotebookCanvasPromptProps } from './notebookCanvasPromptLogic'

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
    ...props
}: Omit<NotebookCanvasPromptProps, 'id'> & { hasApp: boolean; widget?: NotebookAppWidgetLogicProps }): JSX.Element {
    const id = useId()
    const logic = notebookCanvasPromptLogic({ ...props, id })
    const { prompt, sending, error } = useValues(logic)
    const { setPrompt, submit } = useActions(logic)
    const { improveWidget, disabledReason, agentDisabledReason } = props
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
                    onPressCmdEnter={() => submit('agent')}
                    minRows={2}
                    maxLength={20000}
                    disabled={!!sending}
                />
                <div className="flex flex-wrap gap-2">
                    <LemonButton
                        type="primary"
                        size="small"
                        icon={<IconSparkles />}
                        loading={sending === 'agent'}
                        disabledReason={
                            disabledReason ||
                            agentDisabledReason ||
                            (sending === 'widget'
                                ? 'Wait for this request to finish.'
                                : !prompt.trim()
                                  ? 'Describe your app or a change.'
                                  : undefined)
                        }
                        onClick={() => submit('agent')}
                        data-attr="notebook-canvas-send-prompt"
                    >
                        {hasApp ? 'Update app with AI' : 'Build app with AI'}
                    </LemonButton>
                    {improveWidget && (
                        <LemonButton
                            type="secondary"
                            size="small"
                            loading={sending === 'widget'}
                            disabledReason={
                                disabledReason ||
                                (sending === 'agent'
                                    ? 'Wait for this request to finish.'
                                    : !prompt.trim()
                                      ? 'Describe a design change.'
                                      : undefined)
                            }
                            onClick={() => submit('widget')}
                        >
                            Change design only
                        </LemonButton>
                    )}
                </div>
            </div>
            {improveWidget && (
                <p className="text-secondary text-xs mt-1 mb-0">
                    AI can create or update the queries, inputs, and app together. Choose Change design only to use the
                    existing data. AI requests use PostHog AI credits.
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
