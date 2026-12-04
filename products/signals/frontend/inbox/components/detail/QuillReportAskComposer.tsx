import { useActions, useValues } from 'kea'
import { useEffect, useRef, useState } from 'react'

import { Button, Text } from '@posthog/quill'

import { todayReportLogic } from 'scenes/project-homepage/today/todayReportLogic'

import { Composer } from 'products/posthog_ai/frontend/api/composer'

import { isActionCapableReport } from '../../inboxTaskKickoffLogic'

/** The question box that "Ask about it" opens. It stays closed until then, so the report leads the page. */
export function QuillReportAskComposer({ reportId }: { reportId: string }): JSX.Element | null {
    const logic = todayReportLogic({ reportId })
    const { askingAi, composerOpen, draft, currentReport, reportFailed } = useValues(logic)
    const { askAboutReport, setDraft } = useActions(logic)
    const textAreaRef = useRef<HTMLTextAreaElement>(null)
    const [filledFrom, setFilledFrom] = useState<string | null>(null)
    // A suggestion can ask for an action, and only an action-capable report carries actions out.
    const suggestions =
        currentReport && isActionCapableReport(currentReport) ? (currentReport.suggested_prompts ?? []) : []

    useEffect(() => {
        if (composerOpen) {
            textAreaRef.current?.focus({ preventScroll: true })
        }
    }, [composerOpen])

    if (!composerOpen) {
        return null
    }

    const failedReason = "The report didn't load, so the question can't be sent. Refresh the page to try again."
    const disabledReason = currentReport ? undefined : reportFailed ? failedReason : 'The report is still loading.'

    return (
        <div className="flex flex-col gap-2">
            {suggestions.length > 0 && (
                <div className="flex flex-wrap gap-1.5" aria-label="Suggested questions">
                    {suggestions.map((suggestion) => (
                        <Button
                            key={suggestion}
                            size="sm"
                            variant="outline"
                            className="h-auto max-w-full py-1 text-left whitespace-normal"
                            onClick={() => {
                                setDraft(suggestion)
                                setFilledFrom(suggestion)
                                textAreaRef.current?.focus({ preventScroll: true })
                            }}
                            data-attr="inbox-report-suggested-prompt"
                        >
                            {suggestion}
                        </Button>
                    ))}
                </div>
            )}
            <Composer.Root
                value={draft}
                onChange={setDraft}
                onSubmit={() => {
                    askAboutReport(draft.trim(), 'detail_pane', { filledFrom, count: suggestions.length })
                    setFilledFrom(null)
                }}
                textAreaRef={textAreaRef}
                loading={askingAi}
                disabled={askingAi}
                disabledReason={disabledReason}
            >
                <Composer.Frame>
                    <Composer.Field>
                        <Composer.Placeholder>Ask PostHog AI about this report</Composer.Placeholder>
                        <Composer.Textarea
                            maxRows={6}
                            className="[mask-image:linear-gradient(to_bottom,black_calc(100%-1rem),transparent)]"
                            data-attr="inbox-report-prompt-input"
                        />
                    </Composer.Field>
                </Composer.Frame>
                <Composer.Submit data-attr="inbox-report-prompt-submit" />
            </Composer.Root>
            {/* The send button explains this only on hover, so a phone needs it in the page. */}
            {!currentReport && reportFailed && (
                <Text size="xs" variant="muted" render={<p className="m-0" />}>
                    {failedReason}
                </Text>
            )}
        </div>
    )
}
