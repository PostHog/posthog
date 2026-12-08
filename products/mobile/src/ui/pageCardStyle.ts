import { Platform, type ViewStyle } from 'react-native'

import type { ThemeColors } from './theme'
import { radii } from './tokens'

/** The surface of a card in page content. Floating controls use GlassSurface. */
export function pageCardStyle(colors: ThemeColors): ViewStyle {
    return {
        backgroundColor: colors.surface,
        borderRadius: radii.pageCard,
        borderCurve: 'continuous',
        ...(Platform.OS === 'android' && Number(Platform.Version) < 28
            ? { elevation: 5 }
            : { boxShadow: `0px 6px 24px ${colors.pageCardShadow}` }),
    }
}
