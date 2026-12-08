import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { LemonTable } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { humanFriendlyNumber, percentage } from 'lib/utils/numbers'

import { broadcastABTestLogic } from './broadcastABTestLogic'

/** A send's A/B test: each variant's numbers, the verdict, the deadline and what the rest of the audience got. */
export function BroadcastABTestReport({
    broadcastId,
    runId,
}: {
    broadcastId: string
    runId: string
}): JSX.Element | null {
    const { results } = useValues(broadcastABTestLogic({ id: broadcastId }))
    const { loadResults } = useActions(broadcastABTestLogic({ id: broadcastId }))

    useEffect(() => {
        loadResults(runId)
    }, [runId]) // eslint-disable-line react-hooks/exhaustive-deps

    if (!results) {
        return null
    }
    const metric = results.metric === 'conversion' ? 'Goal conversion' : 'Link click'
    const rows = [
        { variant: 'Variant A', arm: results.control, decided: results.decided_arm === 'control' },
        { variant: 'Variant B', arm: results.test, decided: results.decided_arm === 'test' },
    ]
    return (
        <div className="flex flex-col gap-2 rounded border p-3" data-attr="broadcast-ab-test-report">
            <div className="flex flex-wrap items-baseline justify-between gap-2">
                <h3 className="m-0 text-sm font-semibold">
                    A/B test ({results.mode === 'pilot' ? 'tested on 20%' : 'split 50/50'})
                </h3>
                {results.deadline && !results.decided_at ? (
                    <span className="text-secondary text-xs">
                        Decides <TZLabel time={results.deadline} />
                    </span>
                ) : results.decided_at ? (
                    <span className="text-secondary text-xs">
                        Decided <TZLabel time={results.decided_at} />
                    </span>
                ) : null}
            </div>
            <LemonTable
                size="small"
                dataSource={rows}
                columns={[
                    {
                        title: 'Variant',
                        dataIndex: 'variant',
                        render: (_, row) => (
                            <span>
                                {row.variant}
                                {row.decided ? (
                                    <span>
                                        {results.released_at ? ' (sent to the rest)' : ' (picked for the rest)'}
                                    </span>
                                ) : null}
                            </span>
                        ),
                    },
                    { title: 'People', render: (_, row) => (row.arm ? humanFriendlyNumber(row.arm.samples) : '-') },
                    { title: `${metric} rate`, render: (_, row) => (row.arm ? percentage(row.arm.rate, 1) : '-') },
                ]}
            />
            <span data-attr="broadcast-ab-test-verdict">{results.verdict}</span>
        </div>
    )
}
