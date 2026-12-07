import type { ReactElement, RefObject } from 'react'
import { Platform, StyleSheet, View, type ViewInstance } from 'react-native'

import { useMobileLiquidGlass } from '@/lib/featureFlags'

import { BlurEdge } from './BlurEdge'
import { FadeEdge } from './FadeEdge'
import { useScreenBlurTarget } from './ScreenBlur'
import { layout } from './tokens'
import { useSceneDimensions } from './useSceneDimensions'

export const HEADER_FADE = 8
const HEADER_BLUR_INTENSITY = 26.6
const SOFT_FADE_BEFORE_ROW_END = 24
const SOFT_FADE_AFTER_ROW_END = 46
const SOFT_HEADER_TINT = 0.64

export function HeaderBackdrop({
    fadeStart,
    blurTarget,
}: {
    fadeStart: number
    blurTarget?: RefObject<ViewInstance | null>
}): ReactElement {
    const screenTarget = useScreenBlurTarget()
    const { width } = useSceneDimensions()
    const glass = useMobileLiquidGlass()
    const height = fadeStart + (glass ? SOFT_FADE_AFTER_ROW_END : HEADER_FADE)
    const solid = (fadeStart - (glass ? SOFT_FADE_BEFORE_ROW_END : 0)) / height
    return (
        <View
            // UIKit can retain the old blur mask bounds when the Duo changes display or rotates.
            key={Platform.OS === 'ios' ? `${width}:${height}` : undefined}
            style={[styles.backdrop, { height }]}
        >
            <BlurEdge
                solid={solid}
                curve="smooth"
                intensity={HEADER_BLUR_INTENSITY}
                blurTarget={blurTarget ?? screenTarget}
            />
            <FadeEdge
                direction="down"
                solid={solid}
                curve="smooth"
                opacity={glass ? SOFT_HEADER_TINT : layout.chromeTint}
            />
        </View>
    )
}

const styles = StyleSheet.create({
    backdrop: { position: 'absolute', top: 0, left: 0, right: 0, pointerEvents: 'none' },
})
