import { useActions, useValues } from 'kea'

import { IconInfo, IconPlus } from '@posthog/icons'
import { Button, Heading, Skeleton, Switch, Text, Tooltip, TooltipContent, TooltipTrigger } from '@posthog/quill'

import { AiVisibilityBanner } from './AiVisibilityBanner'
import { FREQUENCY_TOOLTIP, NO_SEARCH_NOTE } from './AiVisibilityEnginesSetting'
import { AiVisibilityEnginesTable } from './AiVisibilityEnginesTable'
import { AiVisibilitySetupCostPanel } from './AiVisibilitySetupCostPanel'
import { AiVisibilitySetupKeywordAddForm } from './AiVisibilitySetupKeywordAddForm'
import { aiVisibilitySetupReviewLogic, isSaving } from './aiVisibilitySetupReviewLogic'
import { AiVisibilitySetupRunPanel } from './AiVisibilitySetupRunPanel'
import { AiVisibilitySetupWizardFooter } from './AiVisibilitySetupWizardFooter'
import { contentAutopilotSetupLogic } from './contentAutopilotSetupLogic'
import { FREQUENCY_OPTIONS } from './engineFrequency'
import { unavailableEngineReason } from './utils'

const SectionHeading = ({
    title,
    info,
    level = 'h4',
}: {
    title: string
    info: string
    level?: 'h3' | 'h4'
}): JSX.Element => (
    <div className="flex items-center gap-1">
        <Heading size="sm" render={level === 'h3' ? <h3 className="m-0" /> : <h4 className="m-0" />}>
            {title}
        </Heading>
        <Tooltip>
            <TooltipTrigger delay={0} render={<Button size="icon-xs" aria-label={`About ${title.toLowerCase()}`} />}>
                <IconInfo />
            </TooltipTrigger>
            <TooltipContent className="max-w-80">{info}</TooltipContent>
        </Tooltip>
    </div>
)

export const AiVisibilitySetupReviewStep = ({ onStartAgain }: { onStartAgain: () => void }): JSX.Element => {
    const {
        prompts,
        keywordRows,
        loadedKeywords,
        engines,
        activePromptCount,
        promptsUpdating,
        keywordsUpdating,
        enginesUpdating,
        promptsFailed,
        keywordsFailed,
    } = useValues(aiVisibilitySetupReviewLogic)
    const { togglePrompt, toggleKeyword, toggleEngine, setEngineFrequency, openAddPrompts, loadPrompts, loadKeywords } =
        useActions(aiVisibilitySetupReviewLogic)
    const { restarting, runInProgress, jobRunning, job } = useValues(contentAutopilotSetupLogic)
    const stepPending = (name: string): boolean =>
        jobRunning && !!job && job.steps.some((step) => step.step === name && step.status !== 'done')
    const settingUp = stepPending('prompts')
    const pickingKeywords = stepPending('keywords')
    const { setWizardStep } = useActions(contentAutopilotSetupLogic)
    const costEngines = engines
        .filter((engine) => engine.enabled && engine.available)
        .map(({ engine, frequency }) => ({ engine, frequency }))
    const keywordsOn = keywordRows.filter((row) => row.id !== null).length

    return (
        <div data-attr="ai-visibility-setup-review">
            <div className="flex flex-col items-start gap-6 lg:flex-row">
                <div className="flex w-full min-w-0 flex-1 flex-col gap-6">
                    <SectionHeading
                        level="h3"
                        title="Review what PostHog set up"
                        info="Turn off anything you don't want to track. Each engine that's on answers every prompt that's on, on its schedule, and the keywords are counted in every answer."
                    />

                    <AiVisibilitySetupRunPanel />

                    <section className="flex flex-col gap-2" data-attr="ai-visibility-setup-review-engines">
                        <SectionHeading
                            title="Engines"
                            info="More engines, and how many web searches each one runs per answer, are in settings."
                        />
                        <AiVisibilityEnginesTable
                            engines={engines}
                            loading={false}
                            frequencyOptions={FREQUENCY_OPTIONS}
                            frequencyTooltip={FREQUENCY_TOOLTIP}
                            noSearchNote={NO_SEARCH_NOTE}
                            disabledReason={(setting) =>
                                unavailableEngineReason(setting) ??
                                (isSaving(enginesUpdating, setting.engine) ? 'Saving…' : undefined)
                            }
                            onChange={(engine, { enabled, frequency }) =>
                                frequency ? setEngineFrequency(engine, frequency) : toggleEngine(engine, !!enabled)
                            }
                        />
                    </section>

                    <section className="flex flex-col gap-2" data-attr="ai-visibility-setup-review-prompts">
                        <div className="flex flex-wrap items-end justify-between gap-2">
                            <SectionHeading
                                title={
                                    prompts?.length
                                        ? `Prompts: ${activePromptCount} of ${prompts.length} on`
                                        : 'Prompts'
                                }
                                info="The questions the engines answer. Turn one off to stop checking it."
                            />
                            <Button
                                variant="outline"
                                size="sm"
                                onClick={openAddPrompts}
                                disabledReason={
                                    runInProgress
                                        ? 'You can add your own prompts once setup and its first check finish'
                                        : undefined
                                }
                                data-attr="ai-visibility-setup-review-add-prompts"
                            >
                                <IconPlus />
                                Add my own prompts
                            </Button>
                        </div>
                        {prompts && !(settingUp && prompts.length === 0) ? (
                            <ul className="m-0 flex list-none flex-col divide-y rounded-md border p-0">
                                {prompts.map((prompt) => (
                                    <li key={prompt.id} className="flex items-center gap-3 px-3 py-2">
                                        <Switch
                                            checked={prompt.active}
                                            onCheckedChange={(active) => togglePrompt(prompt.id, active)}
                                            disabledReason={promptsUpdating[prompt.id] ? 'Saving…' : undefined}
                                            aria-label={prompt.prompt}
                                            data-attr="ai-visibility-setup-review-prompt"
                                        />
                                        <span className={prompt.active ? 'flex-1' : 'flex-1 text-muted-foreground'}>
                                            {prompt.prompt}
                                        </span>
                                        {prompt.topic ? (
                                            <Text size="xs" variant="muted" render={<span className="shrink-0" />}>
                                                {prompt.topic}
                                            </Text>
                                        ) : null}
                                    </li>
                                ))}
                            </ul>
                        ) : settingUp ? (
                            <Text size="sm" variant="muted" render={<p className="m-0" />}>
                                PostHog is writing your prompts. They show here once saved.
                            </Text>
                        ) : promptsFailed ? (
                            <AiVisibilityBanner type="error" action={{ children: 'Try again', onClick: loadPrompts }}>
                                Your prompts didn't load.
                            </AiVisibilityBanner>
                        ) : (
                            <Skeleton className="h-40 w-full" />
                        )}
                    </section>

                    <section className="flex flex-col gap-2" data-attr="ai-visibility-setup-review-keywords">
                        <SectionHeading
                            title={
                                keywordRows.length ? `Keywords: ${keywordsOn} of ${keywordRows.length} on` : 'Keywords'
                            }
                            info="How often AI answers bring up these keywords. The Keywords tab shows them next to your Google search numbers. Keywords don't add checks."
                        />
                        {keywordsFailed ? (
                            <AiVisibilityBanner type="error" action={{ children: 'Try again', onClick: loadKeywords }}>
                                Your keywords didn't load.
                            </AiVisibilityBanner>
                        ) : null}
                        {loadedKeywords ? (
                            keywordRows.length > 0 ? (
                                <>
                                    <ul className="m-0 flex list-none flex-wrap gap-2 p-0">
                                        {keywordRows.map((row) => (
                                            <li key={row.keyword} className="min-w-0 max-w-full">
                                                <label className="flex min-w-0 cursor-pointer items-center gap-2 rounded-md border px-2 py-1">
                                                    <Switch
                                                        size="sm"
                                                        checked={row.id !== null}
                                                        onCheckedChange={(on) => toggleKeyword(row, on)}
                                                        disabledReason={
                                                            isSaving(keywordsUpdating, row.keyword)
                                                                ? 'Saving…'
                                                                : undefined
                                                        }
                                                        data-attr="ai-visibility-setup-review-keyword"
                                                    />
                                                    <Tooltip>
                                                        <TooltipTrigger
                                                            render={
                                                                <span
                                                                    className={
                                                                        row.id !== null
                                                                            ? 'min-w-0 truncate'
                                                                            : 'min-w-0 truncate text-muted-foreground'
                                                                    }
                                                                />
                                                            }
                                                        >
                                                            {row.keyword}
                                                        </TooltipTrigger>
                                                        <TooltipContent className="max-w-80 break-words">
                                                            {row.keyword}
                                                        </TooltipContent>
                                                    </Tooltip>
                                                </label>
                                            </li>
                                        ))}
                                    </ul>
                                    <AiVisibilitySetupKeywordAddForm />
                                </>
                            ) : pickingKeywords ? (
                                <Text size="sm" variant="muted" render={<p className="m-0" />}>
                                    PostHog picks keywords after the prompts. They show here once saved.
                                </Text>
                            ) : (
                                <AiVisibilitySetupKeywordAddForm />
                            )
                        ) : keywordsFailed ? null : (
                            <Skeleton className="h-16 w-full" />
                        )}
                    </section>
                </div>
                <div className="w-full shrink-0 lg:sticky lg:top-4 lg:w-80">
                    <AiVisibilitySetupCostPanel prompts={activePromptCount} engines={costEngines} />
                </div>
            </div>

            <AiVisibilitySetupWizardFooter
                backActions={
                    <Button
                        variant="outline"
                        onClick={onStartAgain}
                        loading={restarting}
                        data-attr="ai-visibility-setup-start-again"
                    >
                        Start again
                    </Button>
                }
            >
                <Button
                    variant="primary"
                    onClick={() => setWizardStep('results')}
                    disabledReason={runInProgress ? 'Wait for the first check, or stop it' : undefined}
                    data-attr="ai-visibility-setup-next-results"
                >
                    Next
                </Button>
            </AiVisibilitySetupWizardFooter>
        </div>
    )
}
