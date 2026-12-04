import { useContext } from 'react'
import { useWindowDimensions } from 'react-native'
import { useSafeAreaInsets } from 'react-native-safe-area-context'
import { useDisplayRegions } from '@/ui/displayRegionContext'
import { adaptiveLayout } from './adaptiveLayout'
import { AppLayoutViewportContext } from './sceneDimensions'
import { useNativeRail } from './useNativeRail'

export function useAppLayout(): ReturnType<typeof adaptiveLayout> {
    const { width, height } = useWindowDimensions()
    const { left, right } = useSafeAreaInsets()
    const regions = useDisplayRegions()
    const nativeRail = useNativeRail()
    const viewport = useContext(AppLayoutViewportContext)
    return adaptiveLayout(width, height, left, right, regions, nativeRail, nativeRail ? viewport : null)
}
