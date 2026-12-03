import { type ReactElement, type ReactNode, useCallback, useMemo, useRef } from 'react'
import { type LayoutChangeEvent, StyleSheet, View } from 'react-native'
import Animated, { useAnimatedStyle, useSharedValue, withTiming } from 'react-native-reanimated'
import { useReservedRegions } from 'react-native-reserved-regions'
import { SafeAreaView, useSafeAreaInsets } from 'react-native-safe-area-context'

import { DisplayRegionContext } from './displayRegionContext'
import { OverlayHost } from './OverlayPortal'
import { SceneFrame } from './SceneFrame'
import { motion } from './tokens'

export function MobileScene({
    children,
    animateWidth = false,
}: {
    children: ReactNode
    animateWidth?: boolean
}): ReactElement {
    const regions = useReservedRegions()
    const { left } = useSafeAreaInsets()
    // Measure outside navigator transitions; a translated scene can otherwise retain an offset fold frame.
    const localRegions = useMemo(
        () => regions.map((region) => ({ ...region, frame: { ...region.frame, x: region.frame.x - left } })),
        [regions, left]
    )
    const scene = (
        <DisplayRegionContext.Provider value={localRegions}>
            <SceneFrame>
                <OverlayHost>{children}</OverlayHost>
            </SceneFrame>
        </DisplayRegionContext.Provider>
    )
    return (
        <SafeAreaView edges={['left', 'right']} style={styles.fill}>
            {animateWidth ? <AnimatedSceneWidth>{scene}</AnimatedSceneWidth> : scene}
        </SafeAreaView>
    )
}

function AnimatedSceneWidth({ children }: { children: ReactNode }): ReactElement {
    const lastWidth = useRef<number | null>(null)
    const width = useSharedValue<number | '100%'>('100%')
    const style = useAnimatedStyle(() => ({ width: width.get() }))

    // Measure after the native safe area applies the rail inset. JS can still have the outer window's inset here.
    const measure = useCallback(
        ({ nativeEvent: { layout } }: LayoutChangeEvent): void => {
            if (layout.width <= 0 || layout.width === lastWidth.current) return
            width.set(lastWidth.current === null ? layout.width : withTiming(layout.width, { duration: motion.fade }))
            lastWidth.current = layout.width
        },
        [width]
    )

    return (
        <View style={styles.viewport} onLayout={measure}>
            <Animated.View style={[styles.fill, style]}>{children}</Animated.View>
        </View>
    )
}

const styles = StyleSheet.create({ fill: { flex: 1 }, viewport: { flex: 1, overflow: 'hidden' } })
