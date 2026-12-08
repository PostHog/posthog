import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { LemonButton, LemonDialog, LemonInput, LemonSegmentedButton, LemonSelect } from '@posthog/lemon-ui'

import { LemonRadio } from 'lib/lemon-ui/LemonRadio'

import { broadcastABTestLogic } from '../broadcastABTestLogic'
import { broadcastWizardLogic, hasABTestGoal } from '../broadcastWizardLogic'

/** Turns on an A/B test for an email broadcast, switches the editor between variants, and sets how the test is judged. */
export function BroadcastABTestPanel(): JSX.Element {
    const { abTest, editingVariant, email, broadcast, stepValidationErrors } = useValues(broadcastWizardLogic)
    const { setABTest, setEditingVariant } = useActions(broadcastWizardLogic)
    const id = broadcast?.id ?? 'new'
    const { estimate: savedEstimate } = useValues(broadcastABTestLogic({ id }))
    const { loadEstimate } = useActions(broadcastABTestLogic({ id }))

    // The estimate reads the saved broadcast, so it reloads once an autosave changes what it depends on.
    const savedConfig = (type: string): Record<string, any> | undefined =>
        broadcast?.actions?.find((action) => action.type === type)?.config as Record<string, any> | undefined
    const savedTest = savedConfig('ab_test')
    const savedAudience = savedConfig('trigger')?.filters
    // A goal test without a goal has nothing to estimate, and the panel already says so.
    const estimable = savedTest && (savedTest.metric !== 'conversion' || hasABTestGoal(savedTest.goal))
    const estimateInputs = estimable
        ? JSON.stringify([savedTest.metric, savedTest.goal, savedTest.deadline_hours, savedAudience])
        : null
    useEffect(() => {
        if (abTest && estimateInputs) {
            loadEstimate()
        }
    }, [!!abTest, estimateInputs]) // eslint-disable-line react-hooks/exhaustive-deps

    if (!abTest) {
        return (
            <div>
                <LemonButton
                    type="secondary"
                    size="small"
                    onClick={() => setABTest({ email, metric: 'clicks', deadlineHours: null, mode: 'split' })}
                    data-attr="broadcast-ab-test-add"
                >
                    Add A/B test
                </LemonButton>
            </div>
        )
    }

    // Until the autosave lands, an estimate for another metric or deadline would mislead.
    const estimate =
        savedEstimate &&
        savedTest?.metric === abTest.metric &&
        (savedTest?.deadline_hours ?? null) === abTest.deadlineHours
            ? savedEstimate
            : null
    const outcomes = abTest.metric === 'conversion' ? 'conversions' : 'clicks'
    const tooFew =
        estimate && estimate.expected_outcomes_per_arm < estimate.required_outcomes_per_arm
            ? `Each 10% variant needs about ${estimate.required_outcomes_per_arm} ${outcomes} to pick a winner, and this audience can expect ${estimate.expected_outcomes_per_arm}. Split the audience 50/50, or decide later.`
            : undefined
    const goalError = stepValidationErrors.content.find((error) => error.startsWith('Add a goal to judge'))
    return (
        <div className="flex flex-col gap-3 rounded border p-3" data-attr="broadcast-ab-test-panel">
            <div className="flex items-center justify-between gap-2">
                <LemonSegmentedButton
                    size="small"
                    value={editingVariant}
                    onChange={setEditingVariant}
                    options={[
                        { value: 'a', label: 'Variant A' },
                        { value: 'b', label: 'Variant B' },
                    ]}
                    data-attr="broadcast-ab-test-variant"
                />
                <LemonButton
                    type="tertiary"
                    status="danger"
                    size="small"
                    onClick={() =>
                        LemonDialog.open({
                            title: 'Remove the A/B test?',
                            description: "Variant B's email is deleted.",
                            primaryButton: { children: 'Remove', status: 'danger', onClick: () => setABTest(null) },
                            secondaryButton: { children: 'Cancel' },
                        })
                    }
                    data-attr="broadcast-ab-test-remove"
                >
                    Remove A/B test
                </LemonButton>
            </div>
            <div className="flex flex-wrap items-end gap-3">
                <div className="flex flex-col gap-1">
                    <span className="font-semibold">Judge the test on</span>
                    <LemonSelect
                        size="small"
                        value={abTest.metric}
                        onChange={(metric) => setABTest({ ...abTest, metric })}
                        options={[
                            { value: 'clicks', label: 'Link clicks' },
                            { value: 'conversion', label: 'Goal conversions' },
                        ]}
                        aria-label="Judge the test on"
                        data-attr="broadcast-ab-test-metric"
                    />
                    {goalError ? <span className="text-danger text-xs">{goalError}</span> : null}
                </div>
                <div className="flex flex-col gap-1">
                    <span className="font-semibold">Decide after (hours)</span>
                    <LemonInput
                        size="small"
                        type="number"
                        min={1}
                        max={168}
                        step={1}
                        className="w-24"
                        placeholder={abTest.metric === 'conversion' ? '24' : '4'}
                        value={abTest.deadlineHours ?? undefined}
                        // The API takes whole hours from 1 to 168, and a save it refuses would fail quietly.
                        onChange={(hours) =>
                            setABTest({
                                ...abTest,
                                deadlineHours: hours ? Math.min(168, Math.max(1, Math.round(hours))) : null,
                            })
                        }
                        aria-label="Decide after (hours)"
                        data-attr="broadcast-ab-test-deadline"
                    />
                </div>
            </div>
            <LemonRadio
                value={abTest.mode}
                onChange={(mode) => setABTest({ ...abTest, mode })}
                options={[
                    {
                        value: 'split',
                        label: 'Split the audience 50/50',
                        description: 'Each variant goes to half the audience. You see which did better.',
                    },
                    {
                        value: 'pilot',
                        label: 'Test on 20%, then send the winner',
                        description: estimate
                            ? `Each variant goes to 10% first. The other 80% gets the winner when the test ends. Expect about ${estimate.expected_outcomes_per_arm} ${outcomes} per variant.`
                            : 'Each variant goes to 10% first. The other 80% gets the winner when the test ends.',
                        disabledReason: abTest.mode === 'pilot' ? undefined : tooFew,
                    },
                ]}
                data-attr="broadcast-ab-test-mode"
            />
            {abTest.mode === 'pilot' && tooFew ? <span className="text-danger text-xs">{tooFew}</span> : null}
        </div>
    )
}
