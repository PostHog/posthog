import type { ReactElement } from 'react'
import { Text, View } from 'react-native'

import type { EvidenceBlock } from '@/model/types'
import { pageCardStyle } from '@/ui/pageCardStyle'
import { createStyles } from '@/ui/theme'
import { type } from '@/ui/tokens'

type TraceBlock = Extract<EvidenceBlock, { kind: 'trace' }>

export function EvidenceTrace({ block }: { block: TraceBlock }): ReactElement {
    const styles = useStyles()
    return (
        <View style={styles.card}>
            <Text style={[styles.mono, styles.error]}>{block.error}</Text>
            <View>
                {block.frames.map((frame, index) => (
                    <Text key={`${frame.fn}-${frame.loc}`} style={[styles.mono, styles.frame]}>
                        at <Text style={index === 0 ? styles.firstFn : undefined}>{frame.fn}</Text> ({frame.loc})
                    </Text>
                ))}
            </View>
            {block.footer ? <Text style={[styles.mono, styles.footer]}>{block.footer}</Text> : null}
        </View>
    )
}

const useStyles = createStyles(({ colors }) => ({
    card: {
        ...pageCardStyle(colors),
        backgroundColor: colors.terminal,
        paddingVertical: 14,
        paddingHorizontal: 16,
        gap: 8,
    },
    mono: {
        ...type.mono,
    },
    error: {
        color: colors.orangeLight,
    },
    frame: {
        color: colors.onTerminalMuted,
    },
    firstFn: {
        color: colors.onTerminal,
    },
    footer: {
        color: colors.onTerminalMuted,
        paddingTop: 8,
        borderTopWidth: 1,
        borderTopColor: colors.darkDivider,
    },
}))
