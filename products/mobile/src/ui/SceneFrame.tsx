import { type ReactElement, type ReactNode, useCallback, useState } from 'react'
import { type LayoutChangeEvent, type StyleProp, StyleSheet, View, type ViewStyle } from 'react-native'

import { AppLayoutViewportContext, SceneDimensionsContext, type SceneSize } from './sceneDimensions'
import { useSceneDimensions } from './useSceneDimensions'

const UNMEASURED_VIEWPORT: SceneSize = { width: 0, height: 0 }

export function SceneFrame({
    children,
    style,
    measureAppLayout = false,
}: {
    children: ReactNode
    style?: StyleProp<ViewStyle>
    measureAppLayout?: boolean
}): ReactElement {
    const parent = useSceneDimensions()
    const [size, setSize] = useState<SceneSize | null>(null)
    const measure = useCallback(({ nativeEvent: { layout } }: LayoutChangeEvent): void => {
        setSize((previous) =>
            previous?.width === layout.width && previous.height === layout.height
                ? previous
                : { width: layout.width, height: layout.height }
        )
    }, [])
    const scene = <SceneDimensionsContext.Provider value={size ?? parent}>{children}</SceneDimensionsContext.Provider>
    return (
        <View style={[styles.frame, style]} onLayout={measure}>
            {measureAppLayout ? (
                <AppLayoutViewportContext.Provider value={size ?? UNMEASURED_VIEWPORT}>
                    {scene}
                </AppLayoutViewportContext.Provider>
            ) : (
                scene
            )}
        </View>
    )
}

const styles = StyleSheet.create({ frame: { flex: 1, minWidth: 0, minHeight: 0 } })
