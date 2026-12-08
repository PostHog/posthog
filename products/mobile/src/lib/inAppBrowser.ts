import * as WebBrowser from 'expo-web-browser'
import { Platform } from 'react-native'

// Without a browser package, Android launches an implicit intent that a verified app link resolves back to this app.
async function androidBrowserPackage(): Promise<string> {
    const { preferredBrowserPackage, defaultBrowserPackage, browserPackages } =
        await WebBrowser.getCustomTabsSupportingBrowsersAsync()
    const browserPackage = preferredBrowserPackage ?? defaultBrowserPackage ?? browserPackages[0]
    if (!browserPackage) {
        throw new Error('No browser supports Custom Tabs')
    }
    return browserPackage
}

/**
 * Opens a link that the system would hand back to this app, such as an inbox report, in an in-app browser. Resolves
 * when the browser starts, because on iOS `openBrowserAsync` resolves only when the user closes it. Rejects on Android
 * when no installed browser supports Custom Tabs.
 */
export async function openInAppBrowser(url: string): Promise<void> {
    const options = Platform.OS === 'android' ? { browserPackage: await androidBrowserPackage() } : undefined
    WebBrowser.openBrowserAsync(url, options).catch(() => undefined)
}
