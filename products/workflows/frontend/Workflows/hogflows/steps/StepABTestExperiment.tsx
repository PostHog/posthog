import { useValues } from 'kea'

import { IconCheck, IconQuestion, IconWarning } from '@posthog/icons'
import { LemonBanner, LemonSkeleton, LemonTag, Link, Tooltip } from '@posthog/lemon-ui'
import {
    Metric,
    MetricDelta,
    MetricHeader,
    MetricSubtitle,
    MetricTitle,
    MetricValue,
} from '@posthog/quill-components/metric'

import { getSeriesColor } from 'lib/colors'
import { dayjs } from 'lib/dayjs'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { LemonProgress } from 'lib/lemon-ui/LemonProgress'
import { ChartCell } from 'scenes/experiments/MetricsView/new/ChartCell'
import { urls } from 'scenes/urls'

import { ExperimentMetric, ExperimentQueryResponse } from '~/queries/schema/schema-general'

import type { ExperimentApi } from 'products/experiments/frontend/generated/api.schemas'

import { abTestExperimentLogic } from './abTestExperimentLogic'
import { experimentSplit } from './abTestSplitsLogic'
import {
    ABTestState,
    abTestMaturity,
    abTestSplitText,
    abTestState,
    abTestVerdict,
    chanceText,
    deltaInterval,
    guardrailWorseFor,
    leadingVariant,
    maturityCaption,
    percent,
    rate,
    shippedVariant,
    variantLabel,
    windowDays,
} from './abTestSummary'

const signedPercent = (value: number): string => `${value >= 0 ? '+' : '-'}${percent(Math.abs(value))}`

/** A published test's results and setup live in its experiment, so the panel reads them from there. */
export function StepABTestExperiment({
    experimentId,
    holdout = false,
    arms,
}: {
    experimentId: number
    holdout?: boolean
    /** The split as published, which a ship leaves unchanged. */
    arms?: { weight: number }[]
}): JSX.Element {
    const { experiment, experimentLoading, results, resultsLoading } = useValues(
        abTestExperimentLogic({ experimentId, withResults: true })
    )

    if (experimentLoading && !experiment) {
        return <LemonSkeleton className="h-24 w-full" />
    }
    if (!experiment) {
        return (
            <div className="text-sm text-secondary">
                Couldn't load this test's experiment.{' '}
                <Link to={urls.experiment(experimentId)} target="_blank">
                    Open it
                </Link>{' '}
                to see the test.
            </div>
        )
    }

    const metric = experiment.metrics?.[0] as ExperimentMetric | undefined
    const state = abTestState(experiment)
    const shipped = shippedVariant(experiment)
    const control = results?.primary?.baseline
    const challenger = results?.primary?.variant_results?.[0]
    const leader = leadingVariant(control, challenger)
    const testChance = challenger && 'chance_to_win' in challenger ? (challenger.chance_to_win ?? null) : null
    const chanceOf = (key: string): number | null =>
        testChance === null ? null : key === 'test' ? testChance : 1 - testChance
    // A holdout sends no email, so the auto-ship job skips its guardrails and so does the panel.
    const guardrails = holdout
        ? []
        : (results?.guardrails ?? []).map(({ name, goal, response }) => ({
              name,
              // The job doesn't ship without every guardrail's result, so one that failed to load stays unknown.
              worseFor: response
                  ? guardrailWorseFor(response.baseline, response.variant_results?.[0], goal)
                  : undefined,
          }))
    const worseGuardrail = leader ? guardrails.find((guardrail) => guardrail.worseFor === leader.key) : undefined
    const maturity =
        state === 'testing' && control && challenger
            ? abTestMaturity(
                  dayjs().diff(dayjs(experiment.start_date), 'day', true),
                  metric ? windowDays(metric) : 0,
                  Math.min(control.number_of_samples, challenger.number_of_samples)
              )
            : null
    const unknownGuardrail = guardrails.some((guardrail) => guardrail.worseFor === undefined)

    return (
        <div className="flex flex-col gap-4" data-attr="workflow-ab-test-experiment">
            {state === 'testing' && resultsLoading ? (
                <LemonSkeleton className="h-16 w-full" />
            ) : (
                state && (
                    <VerdictBanner
                        state={state}
                        maturity={maturity}
                        confirmed={
                            !!maturity?.ready && !!challenger?.significant && !worseGuardrail && !unknownGuardrail
                        }
                        verdict={abTestVerdict({
                            state,
                            shipped,
                            maturity,
                            leader,
                            chanceToWin: leader && chanceOf(leader.key),
                            significant: !!challenger?.significant && !unknownGuardrail,
                            worseGuardrail: worseGuardrail?.name ?? null,
                            holdout,
                            failed: !!results && !results.primary,
                        })}
                    />
                )
            )}
            {control && challenger && (
                <ArmTiles
                    control={control}
                    challenger={challenger}
                    chanceOf={chanceOf}
                    metric={metric}
                    holdout={holdout}
                />
            )}
            {guardrails.length > 0 && <GuardrailChips guardrails={guardrails} holdout={holdout} />}
            <TestSetup
                experiment={experiment}
                metric={metric}
                split={abTestSplitText(
                    state,
                    shipped,
                    holdout,
                    experimentSplit(experiment),
                    arms?.map((arm) => arm.weight)
                )}
            />
        </div>
    )
}

function VerdictBanner({
    state,
    maturity,
    confirmed,
    verdict,
}: {
    state: ABTestState
    maturity: ReturnType<typeof abTestMaturity> | null
    confirmed: boolean
    verdict: string
}): JSX.Element {
    // Green once it has shipped or will this hour, amber while it waits, and plain once stopped.
    const tone = state === 'winner' || confirmed ? 'success' : state === 'stopped' ? 'info' : 'warning'
    return (
        <div data-attr="workflow-ab-test-summary">
            <LemonBanner type={tone} hideIcon>
                <div className="flex flex-col gap-2">
                    <span className="font-semibold">{verdict}</span>
                    {maturity && (
                        <div className="flex flex-col gap-1">
                            <LemonProgress
                                percent={maturity.percent}
                                strokeColor={maturity.ready ? 'var(--success)' : 'var(--warning)'}
                            />
                            <span className="text-xs font-normal text-secondary">{maturityCaption(maturity)}</span>
                        </div>
                    )}
                </div>
            </LemonBanner>
        </div>
    )
}

function ArmTiles({
    control,
    challenger,
    chanceOf,
    metric,
    holdout,
}: {
    control: NonNullable<ExperimentQueryResponse['baseline']>
    challenger: NonNullable<ExperimentQueryResponse['variant_results']>[number]
    chanceOf: (key: string) => number | null
    metric: ExperimentMetric | undefined
    holdout: boolean
}): JSX.Element {
    const controlRate = rate(control)
    const interval = deltaInterval(challenger)
    const maxAbs = interval ? Math.max(Math.abs(interval[0]), Math.abs(interval[1])) : 0
    // The same margin Experiments gives its results axis, which is centred on no change.
    const axisRange = maxAbs + Math.max(maxAbs * 0.05, 0.1)
    return (
        <div className="flex flex-col gap-2">
            <div className="grid grid-cols-2 gap-2">
                {[control, challenger].map((stats, index) => {
                    const stat = rate(stats) ?? 0
                    const chance = chanceOf(stats.key)
                    return (
                        <div key={stats.key} className="rounded border bg-surface-primary py-3">
                            <Metric
                                className="px-3"
                                value={stat}
                                formatValue={(value) => `${(value * 100).toFixed(1)}%`}
                                formatChange={(change) => `${change > 0 ? '+' : ''}${Math.round(change)}%`}
                                change={index > 0 && controlRate ? { value: (stat / controlRate - 1) * 100 } : null}
                                subtitle={chance === null ? 'Conversion' : `${chanceText(chance)} chance to win`}
                            >
                                <MetricHeader>
                                    <MetricTitle className="flex min-w-0 items-center gap-1.5">
                                        <span
                                            className="size-2 shrink-0 rounded-full"
                                            // eslint-disable-next-line react/forbid-dom-props
                                            style={{ backgroundColor: getSeriesColor(index) }}
                                        />
                                        {variantLabel(stats.key, holdout)}
                                    </MetricTitle>
                                    <MetricDelta />
                                </MetricHeader>
                                <MetricValue className="mt-1 text-2xl" />
                                <MetricSubtitle className="mt-1" />
                            </Metric>
                        </div>
                    )
                })}
            </div>
            {metric && interval && (
                <div className="overflow-hidden rounded border">
                    <table className="w-full">
                        <tbody>
                            <tr>
                                <ChartCell variantResult={challenger} metric={metric} axisRange={axisRange} />
                            </tr>
                        </tbody>
                    </table>
                    <div className="px-2 pb-1 text-center text-xs text-secondary">
                        {`${variantLabel('test', holdout)}'s likely lift: ${signedPercent(interval[0])} to ${signedPercent(interval[1])}`}
                    </div>
                </div>
            )}
        </div>
    )
}

function GuardrailChips({
    guardrails,
    holdout,
}: {
    /** worseFor is the branch with more of the guardrail, null for neither, and undefined when it didn't load. */
    guardrails: { name: string; worseFor: string | null | undefined }[]
    holdout: boolean
}): JSX.Element {
    return (
        <LemonField.Pure label="Guardrails">
            <div className="flex flex-wrap gap-1" data-attr="workflow-ab-test-guardrails">
                {guardrails.map(({ name, worseFor }) => (
                    <Tooltip
                        key={name}
                        title={
                            worseFor === undefined
                                ? `Couldn't load ${name.toLowerCase()}, so the test won't ship yet`
                                : worseFor
                                  ? `${variantLabel(worseFor, holdout)} has more ${name.toLowerCase()}`
                                  : `Neither branch has more ${name.toLowerCase()}`
                        }
                    >
                        <LemonTag
                            type={worseFor ? 'danger' : 'muted'}
                            icon={
                                worseFor === undefined ? (
                                    <IconQuestion />
                                ) : worseFor ? (
                                    <IconWarning />
                                ) : (
                                    <IconCheck className="text-success" />
                                )
                            }
                        >
                            {name}
                        </LemonTag>
                    </Tooltip>
                ))}
            </div>
        </LemonField.Pure>
    )
}

function TestSetup({
    experiment,
    metric,
    split,
}: {
    experiment: ExperimentApi
    metric: ExperimentMetric | undefined
    split: string
}): JSX.Element {
    const metricWindow = metric?.conversion_window
    const windowText = metricWindow
        ? `${metricWindow} ${metric?.conversion_window_unit}${metricWindow === 1 ? '' : 's'}`
        : null
    return (
        <div className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 rounded border bg-surface-primary p-3 text-sm">
            <span className="text-secondary">Split</span>
            <span>{split}</span>
            <span className="text-secondary">Winning metric</span>
            <span>{`${metric?.name || 'Primary metric'}${windowText ? `, within ${windowText}` : ''}`}</span>
            <span className="text-secondary">Experiment</span>
            <Link to={urls.experiment(experiment.id)} target="_blank" className="truncate">
                {experiment.name}
            </Link>
        </div>
    )
}
