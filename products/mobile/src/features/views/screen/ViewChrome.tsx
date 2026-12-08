import { Stack } from 'expo-router'
import type { ReactElement, ReactNode } from 'react'
import { Platform } from 'react-native'

import { useMobileLiquidGlass } from '@/lib/featureFlags'
import { MoreIcon } from '@/ui/icons/MoreIcon'
import { nativeIcons } from '@/ui/icons/nativeIcons'
import { PillControl } from '@/ui/PillControl'
import { Pressable44 } from '@/ui/Pressable44'
import { ScreenChrome } from '@/ui/ScreenChrome'
import { screenLayout } from '@/ui/screenLayout'
import { createStyles, useColors } from '@/ui/theme'
import type { ScrollTitle } from '@/ui/useScrollTitle'

interface ViewChromeProps {
    accessory?: ReactNode
    nativeAccessory?: ReactNode
    onBack: () => void
    onMore?: () => void
    title?: ScrollTitle
}

export function ViewChrome({ onBack, onMore, title, accessory, nativeAccessory }: ViewChromeProps): ReactElement {
    const colors = useColors()
    const styles = useStyles()
    const glass = useMobileLiquidGlass()
    return (
        <ScreenChrome
            onBack={onBack}
            backTestID="view-back"
            title={title}
            nativeActions={
                Platform.OS === 'ios' ? (
                    <>
                        {nativeAccessory}
                        <Stack.Toolbar.Button
                            iconRenderingMode="template"
                            icon={nativeIcons.more}
                            accessibilityLabel="More"
                            disabled={!onMore}
                            onPress={onMore}
                        />
                    </>
                ) : null
            }
            right={
                <PillControl height={screenLayout.rowHeight}>
                    {accessory}
                    <Pressable44
                        onPress={() => onMore?.()}
                        disabled={!onMore}
                        accessibilityLabel="More"
                        pressedBackground={glass ? colors.pressOverlay : colors.subtleFill}
                        style={styles.button}
                        testID="view-more"
                    >
                        <MoreIcon size={22} color={onMore ? colors.ink : colors.disabled} />
                    </Pressable44>
                </PillControl>
            }
        />
    )
}

const useStyles = createStyles(() => ({
    button: {
        width: 56,
        height: 36,
        borderRadius: 999,
        alignItems: 'center',
        justifyContent: 'center',
    },
}))
