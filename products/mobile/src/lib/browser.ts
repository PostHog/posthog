import * as WebBrowser from 'expo-web-browser'
import { Platform } from 'react-native'

import { openInBrowserApp } from '../../modules/system-browser'

/**
 * Opens a link that the system would hand back to this app, such as an inbox report. Android opens it in the default
 * browser app, because Custom Tabs also hand a verified App Link back to this app. iOS opens it in an in-app browser,
 * which does not follow universal links. Resolves when the browser starts, because on iOS `openBrowserAsync` resolves
 * only when the user closes it. Rejects on Android when no browser can open the link.
 */
export async function openInBrowser(url: string): Promise<void> {
    if (Platform.OS === 'android') {
        await openInBrowserApp(url)
        return
    }
    WebBrowser.openBrowserAsync(url).catch(() => undefined)
}
