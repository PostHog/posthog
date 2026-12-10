import { type ReactElement, type ReactNode, useState } from 'react'
import { type LayoutChangeEvent, type StyleProp, View, type ViewStyle } from 'react-native'
import { GestureDetector } from 'react-native-gesture-handler'
import Animated, { type SharedValue, useAnimatedStyle } from 'react-native-reanimated'
import { useMobileLiquidGlass } from '@/lib/featureFlags'
import type { NativeGesture } from '@/ui/gestureTypes'

import { GlassBackdrop } from './GlassSurface'
import { OverlayPortal } from './OverlayPortal'
import { useScreenBlurTarget } from './ScreenBlur'
import { Scrim } from './Scrim'
import { SceneDimensionsContext } from './sceneDimensions'
import { createStyles, useTheme } from './theme'
import { layout, motion, radii } from './tokens'
import { useOverlayBack, useOverlayTabBarHidden } from './useOverlayBack'
import { useOverlayFrame } from './useOverlayFrame'
import { useOverlayPane } from './useOverlayPane'
import { usePresence } from './usePresence'
import { bottomOffset, useScreenInsets } from './useScreenInsets'
import { useSheetDrag } from './useSheetDrag'

// Glass sheets float over the content, so a lighter dim keeps the screen behind them readable.
const GLASS_SHEET_GUTTER = 8
const GLASS_SCRIM = { light: 'rgba(28,24,12,0.30)', dark: 'rgba(0,0,0,0.52)' } as const

interface BottomSheetProps {
    visible: boolean
    onClose: () => void
    dismissible?: boolean
    children: ReactNode
    paddingHorizontal?: number
    scrollGesture?: NativeGesture
    dragResetKey?: string | null
    keyboardHeight?: SharedValue<number>
    /** Defaults to `surface`. Sheets that hold surface cards use the screen background. */
    backgroundColor?: string
    glass?: boolean
    hideTabBar?: boolean
    maxHeight?: number
    accessibilityLabel?: string
    testID?: string
}

interface SheetChrome {
    scrim: string
    /** Gap below the sheet on a phone. */
    margin: number
    /** Design-frame space below the content. */
    contentBottom: number
    frame: StyleProp<ViewStyle>
    surface: ReactNode
    grabber: StyleProp<ViewStyle>
}

function useSheetChrome(glass: boolean, paneWidth: number, backgroundColor: string | undefined): SheetChrome {
    const { colors, shadows, scheme } = useTheme()
    const styles = useStyles()
    const blurTarget = useScreenBlurTarget()
    if (!glass) {
        return {
            scrim: colors.scrimDark,
            margin: 0,
            contentBottom: 40,
            frame: [shadows.bottomSheet, { width: '100%', backgroundColor: backgroundColor ?? colors.surface }],
            surface: null,
            grabber: styles.grabber,
        }
    }
    // A floating glass sheet already clears the screen edge by its margin, so its content sits lower.
    return {
        scrim: GLASS_SCRIM[scheme],
        margin: GLASS_SHEET_GUTTER,
        contentBottom: 16,
        frame: [styles.glassSheet, { width: Math.max(0, paneWidth - GLASS_SHEET_GUTTER * 2) }],
        surface: <GlassBackdrop radius={42} variant="thick" blurTarget={blurTarget} />,
        grabber: [styles.grabber, styles.glassGrabber],
    }
}

export function BottomSheet({
    visible,
    onClose,
    dismissible = true,
    children,
    paddingHorizontal = 16,
    scrollGesture,
    dragResetKey,
    keyboardHeight,
    backgroundColor,
    glass,
    hideTabBar = false,
    maxHeight,
    accessibilityLabel,
    testID,
}: BottomSheetProps): ReactElement | null {
    const styles = useStyles()
    const insets = useScreenInsets()
    const pane = useOverlayPane()
    const frame = useOverlayFrame()
    const sceneHeight = pane.height
    const width = pane.width
    const glassEnabled = useMobileLiquidGlass()
    const useGlass = glass ?? glassEnabled
    const chrome = useSheetChrome(useGlass, width, backgroundColor)
    const topInset = pane.y === 0 ? insets.top : 0
    const bottomMargin = width >= 600 ? insets.bottom + 16 : chrome.margin
    const bottomPadding = bottomOffset(insets, chrome.contentBottom)
    const { mounted, progress } = usePresence(visible, motion.sheet)
    const [height, setHeight] = useState(480)
    const { drag, pan } = useSheetDrag(visible, dismissible ? onClose : undefined, scrollGesture, dragResetKey)
    useOverlayTabBarHidden(hideTabBar && mounted)
    useOverlayBack(visible, () => {
        if (dismissible) onClose()
    })

    const sheetStyle = useAnimatedStyle(() => {
        const keyboard = Math.max(pane.y + pane.height - frame.height - (keyboardHeight?.value ?? 0), 0)
        const compactKeyboard = keyboard > 0 && sceneHeight < 480
        const marginBottom = keyboard > 0 ? Math.max(bottomMargin, keyboard + (compactKeyboard ? 4 : 8)) : bottomMargin
        const availableHeight = Math.max(0, sceneHeight - topInset - (compactKeyboard ? 4 : 12) - marginBottom)
        return {
            transform: [{ translateY: (1 - progress.value) * height + drag.value }],
            marginBottom,
            maxHeight: Math.min(availableHeight, maxHeight ?? availableHeight),
            paddingBottom: compactKeyboard ? 8 : keyboard > 0 ? layout.minBottomPadding : bottomPadding,
        }
    })

    if (!mounted) {
        return null
    }

    const onLayout = (event: LayoutChangeEvent): void => setHeight(event.nativeEvent.layout.height)

    return (
        <OverlayPortal>
            <View style={styles.overlay} testID={testID}>
                <Scrim color={chrome.scrim} progress={progress} onPress={dismissible ? onClose : undefined} />
                <View
                    style={{
                        position: 'absolute',
                        left: pane.x,
                        top: pane.y,
                        width: pane.width,
                        height: pane.height,
                        justifyContent: 'flex-end',
                    }}
                    pointerEvents="box-none"
                >
                    <GestureDetector gesture={pan}>
                        <Animated.View
                            accessibilityViewIsModal
                            accessibilityLabel={accessibilityLabel}
                            onLayout={onLayout}
                            style={[
                                styles.sheet,
                                chrome.frame,
                                {
                                    paddingHorizontal,
                                    maxWidth: 600,
                                    alignSelf: 'center',
                                    ...(width >= 600
                                        ? {
                                              borderBottomLeftRadius: radii.sheet,
                                              borderBottomRightRadius: radii.sheet,
                                          }
                                        : {}),
                                },
                                sheetStyle,
                            ]}
                        >
                            {chrome.surface}
                            <View style={chrome.grabber} />
                            <SceneDimensionsContext.Provider
                                value={{
                                    width: Math.min(
                                        useGlass ? Math.max(0, width - GLASS_SHEET_GUTTER * 2) : width,
                                        600
                                    ),
                                    height: sceneHeight,
                                }}
                            >
                                {children}
                            </SceneDimensionsContext.Provider>
                        </Animated.View>
                    </GestureDetector>
                </View>
            </View>
        </OverlayPortal>
    )
}

const useStyles = createStyles(({ colors }) => ({
    overlay: {
        position: 'absolute',
        top: 0,
        right: 0,
        bottom: 0,
        left: 0,
        zIndex: 30,
        justifyContent: 'flex-end',
    },
    sheet: {
        borderTopLeftRadius: radii.sheet,
        borderTopRightRadius: radii.sheet,
        paddingTop: 10,
    },
    glassSheet: { paddingTop: 7 },
    grabber: {
        width: 40,
        height: 5,
        borderRadius: 3,
        backgroundColor: colors.border,
        alignSelf: 'center',
    },
    glassGrabber: { width: 38, backgroundColor: `${colors.ink}38` },
}))
