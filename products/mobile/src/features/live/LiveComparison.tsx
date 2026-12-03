import { type ReactElement, useMemo, useState } from 'react'
import { Text, View } from 'react-native'
import { groupThousands } from '@/model/adapters/text'
import type { LiveActivity } from '@/model/live'
import { ChartLegend, useChartLegend } from '@/ui/chart/ChartLegend'
import { MetricChart } from '@/ui/chart/MetricChart'
import { seriesColor } from '@/ui/chart/palette'
import { SegmentedPill } from '@/ui/SegmentedPill'
import { createStyles, useTheme } from '@/ui/theme'
import { type } from '@/ui/tokens'
import { useLiveComparison } from './hooks'
import { LiveActivityCard } from './LiveActivityCard'
import { LiveCard, LiveCardLoading, LiveCardNote } from './LiveCard'

type ComparisonProps = { filterTestAccounts: boolean; paused: boolean }

export function LiveActivitySwitch({
    activity,
    ...props
}: ComparisonProps & { activity: LiveActivity | null }): ReactElement {
    const [compare, setCompare] = useState(false)
    const styles = useStyles()
    return (
        <View style={styles.container}>
            <SegmentedPill
                segments={['Overview', 'Compare audiences'].map((label, i) => ({
                    key: label,
                    accessibilityLabel: label,
                    selected: compare === Boolean(i),
                    onPress: () => setCompare(Boolean(i)),
                    children: <Text style={styles.label}>{label}</Text>,
                }))}
            />
            {compare ? <Comparison {...props} /> : <LiveActivityCard activity={activity} audience="mixed" />}
        </View>
    )
}

function Comparison({ filterTestAccounts, paused }: ComparisonProps): ReactElement {
    const { chartPalette } = useTheme()
    const styles = useStyles()
    const legend = useChartLegend()
    const state = useLiveComparison(filterTestAccounts, paused)
    const labels = ['Web', 'Mobile']
    const series = useMemo(
        () =>
            state.data?.map((activity, i) => ({
                key: i === 0 ? 'web' : 'mobile',
                label: i === 0 ? 'Web' : 'Mobile',
                color: seriesColor(i, chartPalette),
                points: activity.minutes.map((m) => ({ at: m.at, value: m.users })),
                incompleteFrom: activity.minutes.length - 1,
            })) ?? [],
        [state.data, chartPalette]
    )
    return (
        <LiveCard title="Active users by audience" meta="Last 30 minutes">
            {state.data ? (
                <>
                    <View style={styles.totals}>
                        {state.data.map((activity, i) => (
                            <Text key={labels[i]} style={{ color: seriesColor(i, chartPalette) }}>
                                {labels[i]} · {groupThousands(activity.uniqueVisitors)}
                            </Text>
                        ))}
                    </View>
                    <MetricChart
                        label="Active users per minute by audience"
                        kind="line"
                        interval="minute"
                        series={series}
                        formatValue={groupThousands}
                        height={168}
                        selectionId="live-audiences"
                        hiddenKeys={legend.state.hiddenKeys}
                        trackingContext="view"
                    />
                    <ChartLegend
                        series={series}
                        state={legend.state}
                        onChange={legend.setState}
                        selectionId="live-audiences"
                    />
                </>
            ) : state.failures ? (
                <LiveCardNote text="Couldn’t load audience activity. Retrying…" />
            ) : (
                <LiveCardLoading />
            )}
        </LiveCard>
    )
}

const useStyles = createStyles(({ colors }) => ({
    container: { gap: 8 },
    label: { ...type.buttonSmall, color: colors.ink },
    totals: { flexDirection: 'row', gap: 16 },
}))
