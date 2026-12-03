import { type ReactElement, type ReactNode, useCallback, useMemo, useRef } from 'react'
import { type LayoutChangeEvent, StyleSheet } from 'react-native'
import Animated, { useAnimatedStyle, useSharedValue, withTiming } from 'react-native-reanimated'
import { ReservedRegionsProvider, useReservedRegions } from 'react-native-reserved-regions'
import { SafeAreaView, useSafeAreaInsets } from 'react-native-safe-area-context'

import { DisplayRegionContext } from './displayRegionContext'
import { OverlayHost } from './OverlayPortal'
import { SceneFrame } from './SceneFrame'
import { motion } from './tokens'

export function MobileScene({
    children,
    nativeTab = false,
}: {
    children: ReactNode
    nativeTab?: boolean
}): ReactElement {
    const scene = (
        <SceneFrame measureAppLayout={nativeTab}>
            <OverlayHost>{children}</OverlayHost>
        </SceneFrame>
    )
    return (
        <SafeAreaView edges={['left', 'right']} style={styles.fill}>
            {nativeTab ? <NativeTabViewport>{scene}</NativeTabViewport> : <WindowRegions>{scene}</WindowRegions>}
        </SafeAreaView>
    )
}

function WindowRegions({ children }: { children: ReactNode }): ReactElement {
    const regions = useReservedRegions()
    const { left } = useSafeAreaInsets()
    // Measure outside navigator transitions; a translated scene can otherwise retain an offset fold frame.
    const localRegions = useMemo(
        () => regions.map((region) => ({ ...region, frame: { ...region.frame, x: region.frame.x - left } })),
        [regions, left]
    )
    return <DisplayRegionContext.Provider value={localRegions}>{children}</DisplayRegionContext.Provider>
}

function NativeTabViewport({ children }: { children: ReactNode }): ReactElement {
    const lastWidth = useRef<number | null>(null)
    const width = useSharedValue<number | '100%'>('100%')
    const style = useAnimatedStyle(() => ({ width: width.get() }))

    const measure = useCallback(
        ({ nativeEvent: { layout } }: LayoutChangeEvent): void => {
            if (layout.width <= 0 || layout.width === lastWidth.current) return
            width.set(lastWidth.current === null ? layout.width : withTiming(layout.width, { duration: motion.fade }))
            lastWidth.current = layout.width
        },
        [width]
    )

    return (
        <ReservedRegionsProvider style={styles.viewport} onLayout={measure}>
            <Animated.View style={[styles.fill, style]}>{children}</Animated.View>
        </ReservedRegionsProvider>
    )
}

const styles = StyleSheet.create({ fill: { flex: 1 }, viewport: { flex: 1, overflow: 'hidden' } })
