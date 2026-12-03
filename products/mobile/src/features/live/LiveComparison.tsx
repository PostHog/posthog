import { type ReactElement, useEffect, useMemo, useState } from 'react'
import { Text, View } from 'react-native'
import { groupThousands } from '@/model/adapters/text'
import type { LiveActivity } from '@/model/live'
import { ChartLegend, useChartLegend } from '@/ui/chart/ChartLegend'
import { MetricChart } from '@/ui/chart/MetricChart'
import { seriesColor } from '@/ui/chart/palette'
import { SegmentedPill } from '@/ui/SegmentedPill'
import { createStyles, useTheme } from '@/ui/theme'
import { type } from '@/ui/tokens'
import { trackLiveActivityModeChanged, trackLiveComparisonResult } from './analytics'
import { useLiveComparison } from './hooks'
import { LiveActivityCard } from './LiveActivityCard'
import { LiveCard, LiveCardLoading, LiveCardNote } from './LiveCard'

const modes = [
    { key: 'overview', label: 'Overview' },
    { key: 'compare', label: 'Compare audiences' },
] as const

type ComparisonProps = { filterTestAccounts: boolean; paused: boolean }

export function LiveActivitySwitch({
    activity,
    ...props
}: ComparisonProps & { activity: LiveActivity | null }): ReactElement {
    const [mode, setMode] = useState<'overview' | 'compare'>('overview')
    const styles = useStyles()
    return (
        <View style={styles.container}>
            <SegmentedPill
                segments={modes.map(({ key, label }) => ({
                    key,
                    accessibilityLabel: label,
                    selected: mode === key,
                    onPress: () => {
                        if (mode === key) return
                        setMode(key)
                        trackLiveActivityModeChanged({ mode: key })
                    },
                    children: <Text style={styles.label}>{label}</Text>,
                }))}
            />
            {mode === 'compare' ? <Comparison {...props} /> : <LiveActivityCard activity={activity} audience="mixed" />}
        </View>
    )
}

function Comparison({ filterTestAccounts, paused }: ComparisonProps): ReactElement {
    const { chartPalette } = useTheme()
    const styles = useStyles()
    const legend = useChartLegend()
    const state = useLiveComparison(filterTestAccounts, paused)
    const failed = state.failures > 0
    const outcome = failed ? (state.data ? 'refresh_failed' : 'load_failed') : state.data ? 'loaded' : null
    useEffect(() => {
        if (outcome) trackLiveComparisonResult({ outcome })
    }, [outcome])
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
                    {failed && <LiveCardNote text="Couldn’t refresh audience activity. Showing the last update." />}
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
                        trackingContext="live_comparison"
                    />
                    <ChartLegend
                        series={series}
                        state={legend.state}
                        onChange={legend.setState}
                        trackingContext="live_comparison"
                        selectionId="live-audiences"
                    />
                </>
            ) : failed ? (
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
