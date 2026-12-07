import { type ReactElement, useState } from 'react'
import { ActivityIndicator, Text, View } from 'react-native'

import { useAsyncAction } from '@/lib/useAsyncAction'
import type { ReportView } from '@/model/types'
import { GlassBackdrop } from '@/ui/GlassSurface'
import { ChevronDownIcon } from '@/ui/icons/ChevronDownIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useColors } from '@/ui/theme'
import { iconSizes, radii, type } from '@/ui/tokens'

import { launchExternalHandoff } from './externalHandoff'
import { handoffAgentName, useHandoffPreferenceStore } from './handoffPreferenceStore'

interface HandoffSplitButtonProps {
    report: ReportView
    onHandOff: () => void
    onOpenPicker: () => void
    pending: boolean
    glass?: boolean
}

export function HandoffSplitButton({
    report,
    onHandOff,
    onOpenPicker,
    pending,
    glass = false,
}: HandoffSplitButtonProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    const target = useHandoffPreferenceStore((state) => state.target)
    const agentName = handoffAgentName(target)
    const [error, setError] = useState<string | null>(null)
    const handOff = useAsyncAction(async () => {
        if (pending) {
            return
        }
        setError(null)
        if (target === 'posthog') {
            onHandOff()
            return
        }
        try {
            await launchExternalHandoff(target, report, 'button')
        } catch (cause) {
            setError((cause as Error).message)
        }
    })
    const busy = pending || handOff.pending
    return (
        <>
            {error ? (
                <Text style={styles.error} accessibilityRole="alert" testID="handoff-launch-error">
                    {error}
                </Text>
            ) : null}
            <View style={[styles.button, !glass && styles.solid]}>
                {glass ? <GlassBackdrop radius={26} variant="accent" /> : null}
                <Pressable44
                    onPress={() => void handOff.run()}
                    disabled={busy}
                    haptic="light"
                    accessibilityLabel={`Hand off to ${agentName}`}
                    accessibilityState={{ busy, disabled: busy }}
                    pressedBackground={colors.accentHover}
                    style={[styles.main, glass && styles.glassMain]}
                    testID="handoff-button"
                >
                    {busy ? <ActivityIndicator size="small" color={colors.onAccent} /> : null}
                    <Text style={styles.label} numberOfLines={1}>
                        Hand off to {agentName}
                    </Text>
                </Pressable44>
                <Pressable44
                    onPress={onOpenPicker}
                    disabled={busy}
                    accessibilityLabel="Choose how to hand off"
                    pressedBackground={colors.accentHover}
                    style={[styles.chevron, glass && styles.glassChevron]}
                    testID="handoff-picker-button"
                >
                    <ChevronDownIcon size={iconSizes.inline} color={colors.onAccent} strokeWidth={2.6} />
                </Pressable44>
            </View>
        </>
    )
}

const useStyles = createStyles(({ colors }) => ({
    error: { ...type.metaSmall, color: colors.orange, paddingHorizontal: 4 },
    button: {
        flexDirection: 'row',
        height: 52,
        borderRadius: radii.card,
    },
    solid: { backgroundColor: colors.accent, overflow: 'hidden' },
    glassMain: { borderTopLeftRadius: 26, borderBottomLeftRadius: 26 },
    glassChevron: { borderTopRightRadius: 26, borderBottomRightRadius: 26 },
    main: {
        flex: 1,
        minWidth: 0,
        flexDirection: 'row',
        alignItems: 'center',
        justifyContent: 'center',
        gap: 10,
        paddingHorizontal: 12,
    },
    label: {
        ...type.button,
        color: colors.onAccent,
        flexShrink: 1,
    },
    chevron: {
        width: 56,
        borderLeftWidth: 1,
        borderLeftColor: colors.onAccentDivider,
        alignItems: 'center',
        justifyContent: 'center',
    },
}))
