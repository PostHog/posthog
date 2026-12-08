import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { LemonButton, LemonInput, LemonSegmentedButton, LemonSelect } from '@posthog/lemon-ui'

import { LemonRadio } from 'lib/lemon-ui/LemonRadio'

import { broadcastABTestLogic } from '../broadcastABTestLogic'
import { broadcastWizardLogic } from '../broadcastWizardLogic'

/** Turns on an A/B test for an email broadcast, switches the editor between variants, and sets how the test is judged. */
export function BroadcastABTestPanel(): JSX.Element {
    const { abTest, editingVariant, email, broadcast } = useValues(broadcastWizardLogic)
    const { setABTest, setEditingVariant } = useActions(broadcastWizardLogic)
    const id = broadcast?.id ?? 'new'
    const { estimate } = useValues(broadcastABTestLogic({ id }))
    const { loadEstimate } = useActions(broadcastABTestLogic({ id }))

    // The estimate reads the saved broadcast, so it reloads after each autosave.
    const savedAt = broadcast?.updated_at
    useEffect(() => {
        if (abTest && id !== 'new') {
            loadEstimate()
        }
    }, [!!abTest, abTest?.metric, savedAt]) // eslint-disable-line react-hooks/exhaustive-deps

    if (!abTest) {
        return (
            <div className="flex items-center justify-between gap-2 rounded border p-2">
                <span className="text-secondary">
                    Test two versions of this email and send the one that does better.
                </span>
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

    const outcomes = abTest.metric === 'conversion' ? 'conversions' : 'clicks'
    const tooFewForPilot =
        estimate && estimate.expected_outcomes_per_arm < estimate.required_outcomes_per_arm && abTest.mode !== 'pilot'
            ? `Each 10% variant needs about ${estimate.required_outcomes_per_arm} ${outcomes} to pick a winner, and this audience can expect ${estimate.expected_outcomes_per_arm}. Split the audience 50/50 instead.`
            : undefined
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
                    onClick={() => setABTest(null)}
                    data-attr="broadcast-ab-test-remove"
                >
                    Remove A/B test
                </LemonButton>
            </div>
            <div className="flex flex-wrap items-end gap-3">
                <div className="flex flex-col gap-1">
                    <span className="font-semibold">Winner is the variant with more</span>
                    <LemonSelect
                        size="small"
                        value={abTest.metric}
                        onChange={(metric) => setABTest({ ...abTest, metric })}
                        options={[
                            { value: 'clicks', label: 'Link clicks' },
                            { value: 'conversion', label: 'Goal conversions' },
                        ]}
                        data-attr="broadcast-ab-test-metric"
                    />
                </div>
                <div className="flex flex-col gap-1">
                    <span className="font-semibold">Decide after (hours)</span>
                    <LemonInput
                        size="small"
                        type="number"
                        min={1}
                        className="w-24"
                        placeholder={abTest.metric === 'conversion' ? '24' : '4'}
                        value={abTest.deadlineHours ?? undefined}
                        onChange={(hours) => setABTest({ ...abTest, deadlineHours: hours || null })}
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
                        disabledReason: tooFewForPilot,
                    },
                ]}
                data-attr="broadcast-ab-test-mode"
            />
        </div>
    )
}
