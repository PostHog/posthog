import { requireOptionalNativeModule } from 'expo-modules-core'

interface SystemBrowserNativeModule {
    open(url: string): Promise<void>
}

const native = requireOptionalNativeModule<SystemBrowserNativeModule>('SystemBrowser')

/**
 * Opens the URL in the default browser app on Android, also when the URL is an App Link of this app. Rejects on other
 * platforms, in a build without the module, and when no browser is installed.
 */
export async function openInBrowserApp(url: string): Promise<void> {
    if (!native) {
        throw new Error('The system browser module is not available')
    }
    await native.open(url)
}
