import type { ReactElement } from 'react'
import { Text, View } from 'react-native'

import { useMobileLiquidGlass } from '@/lib/featureFlags'
import type { PinDisplayMode } from '@/model/views'
import { GlassBackdrop, glassPressStyle } from '@/ui/GlassSurface'
import { glassSelectionInk } from '@/ui/glassMaterial'
import { LineChartIcon } from '@/ui/icons/LineChartIcon'
import { RowsIcon } from '@/ui/icons/RowsIcon'
import { Pressable44 } from '@/ui/Pressable44'
import { createStyles, useTheme } from '@/ui/theme'
import { radii } from '@/ui/tokens'

const MODES: readonly PinDisplayMode[] = ['row', 'number', 'chart']

const LABEL: Record<PinDisplayMode, string> = { row: 'Row', number: 'Number', chart: 'Chart' }

interface ModeSegmentProps {
    value: PinDisplayMode
    onChange: (mode: PinDisplayMode) => void
    /** `labels` for the long-press menu, `icons` for the compact toggle in Edit pins. */
    variant: 'labels' | 'icons'
    /** The view's name, for "Show Signups as". */
    name: string
    testIDFor: (mode: PinDisplayMode) => string
}

/** Row, Number or Chart for one pin. */
export function ModeSegment({ value, onChange, variant, name, testIDFor }: ModeSegmentProps): ReactElement {
    const { colors, scheme, shadows } = useTheme()
    const glass = useMobileLiquidGlass()
    const styles = useStyles()
    const icons = variant === 'icons'
    return (
        <View
            style={[icons ? styles.mini : styles.full, glass && styles.glass]}
            accessibilityRole="radiogroup"
            accessibilityLabel={`Show ${name} as`}
        >
            {glass ? <GlassBackdrop radius={icons ? radii.tile : 19} /> : null}
            {MODES.map((mode) => {
                const selected = mode === value
                const color = selected
                    ? glass
                        ? glassSelectionInk(scheme)
                        : colors.ink
                    : icons
                      ? colors.tertiary
                      : colors.secondary
                return (
                    <Pressable44
                        key={mode}
                        onPress={() => onChange(mode)}
                        accessibilityRole="radio"
                        accessibilityLabel={LABEL[mode]}
                        accessibilityState={{ checked: selected }}
                        hitSlop={icons ? { top: 7, bottom: 7 } : 6}
                        haptic="selection"
                        pressedStyle={glass ? glassPressStyle : undefined}
                        style={[
                            icons ? styles.miniButton : styles.fullButton,
                            selected && !glass && [styles.selected, shadows.chip],
                        ]}
                        testID={testIDFor(mode)}
                    >
                        {selected && glass ? <GlassBackdrop radius={icons ? 8 : 16} variant="selection" /> : null}
                        {!icons ? (
                            <Text style={[styles.label, { color }]}>{LABEL[mode]}</Text>
                        ) : mode === 'row' ? (
                            <RowsIcon size={18} color={color} />
                        ) : mode === 'number' ? (
                            <Text style={[styles.numberGlyph, { color }]}>123</Text>
                        ) : (
                            <LineChartIcon size={18} color={color} strokeWidth={1.9} />
                        )}
                    </Pressable44>
                )
            })}
        </View>
    )
}

const useStyles = createStyles(({ colors }) => ({
    full: {
        flexDirection: 'row',
        gap: 2,
        padding: 3,
        borderRadius: radii.pill,
        backgroundColor: colors.sunken,
    },
    glass: { backgroundColor: 'transparent' },
    fullButton: {
        flex: 1,
        height: 32,
        borderRadius: radii.pill,
        alignItems: 'center',
        justifyContent: 'center',
    },
    label: {
        fontSize: 14,
        fontWeight: '600',
    },
    mini: {
        flexDirection: 'row',
        gap: 2,
        padding: 2,
        borderRadius: radii.tile,
        backgroundColor: colors.sunken,
    },
    miniButton: {
        width: 32,
        height: 30,
        borderRadius: 8,
        alignItems: 'center',
        justifyContent: 'center',
    },
    selected: {
        backgroundColor: colors.surface,
    },
    numberGlyph: {
        fontSize: 10,
        lineHeight: 13,
        fontWeight: '700',
    },
}))
