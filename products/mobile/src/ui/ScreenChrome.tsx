import type { ReactElement, ReactNode } from 'react'
import { View } from 'react-native'
import { BackChip } from './BackChip'
import { NativeScreenChrome } from './NativeScreenChrome'
import { StatusBarBackground } from './StatusBarBackground'
import { screenLayout } from './screenLayout'
import { createStyles } from './theme'
import { layout } from './tokens'
import { useNativeRail } from './useNativeRail'
import { topOffset, useScreenInsets } from './useScreenInsets'

export interface ScreenChromeProps {
    onBack: () => void
    backTestID: string
    right?: ReactNode
    nativeActions?: ReactNode
}

export function ScreenChrome({ onBack, backTestID, right, nativeActions }: ScreenChromeProps): ReactElement {
    const nativeRail = useNativeRail()
    const styles = useStyles()
    const insets = useScreenInsets()
    if (nativeRail) {
        return <NativeScreenChrome onBack={onBack} backTestID={backTestID} nativeActions={nativeActions} />
    }
    return (
        <View style={[styles.chrome, { paddingTop: topOffset(insets, screenLayout.top) }]}>
            <StatusBarBackground />
            <BackChip onPress={onBack} testID={backTestID} />
            {right}
        </View>
    )
}

const useStyles = createStyles(() => ({
    chrome: {
        position: 'absolute',
        top: 0,
        left: 0,
        right: 0,
        zIndex: 20,
        flexDirection: 'row',
        alignItems: 'center',
        justifyContent: 'space-between',
        paddingHorizontal: layout.detailGutter,
        paddingBottom: screenLayout.bottomPadding,
        pointerEvents: 'box-none',
    },
}))
