import type { ReactElement } from 'react'
import { Text, View } from 'react-native'

import type { EvidenceBlock } from '@/model/types'
import { MonoText } from '@/ui/MonoText'
import { pageCardStyle } from '@/ui/pageCardStyle'
import { createStyles, useColors } from '@/ui/theme'
import { prettyWrap, type } from '@/ui/tokens'

type QuotesBlock = Extract<EvidenceBlock, { kind: 'quotes' }>

export function EvidenceQuotes({ block }: { block: QuotesBlock }): ReactElement {
    const styles = useStyles()
    const colors = useColors()
    return (
        <View style={styles.list}>
            {block.quotes.map((quote) => (
                <View key={`${quote.who}-${quote.text}`} style={styles.card}>
                    <Text style={[styles.text, prettyWrap]} lineBreakStrategyIOS="standard">
                        {quote.text}
                    </Text>
                    <MonoText size={11} color={colors.secondary}>
                        {quote.who}
                    </MonoText>
                </View>
            ))}
        </View>
    )
}

const useStyles = createStyles(({ colors }) => ({
    list: {
        gap: 16,
    },
    card: {
        ...pageCardStyle(colors),
        paddingVertical: 14,
        paddingHorizontal: 16,
        gap: 8,
    },
    text: {
        ...type.bodySmall,
        color: colors.ink,
    },
}))
