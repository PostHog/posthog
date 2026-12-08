import * as WebBrowser from 'expo-web-browser'
import { Platform } from 'react-native'

import { openInAppBrowser } from './inAppBrowser'

jest.mock('expo-web-browser', () => ({
    openBrowserAsync: jest.fn().mockResolvedValue({ type: 'opened' }),
    getCustomTabsSupportingBrowsersAsync: jest.fn(),
}))

const URL = 'https://us.posthog.com/project/2/inbox/reports/abc-123'

describe('openInAppBrowser', () => {
    const os = Platform.OS
    beforeEach(() => {
        jest.clearAllMocks()
    })
    afterEach(() => {
        Platform.OS = os
    })

    it('names a Custom Tabs browser on Android, so a verified app link cannot reopen this app', async () => {
        Platform.OS = 'android'
        jest.mocked(WebBrowser.getCustomTabsSupportingBrowsersAsync).mockResolvedValue({
            defaultBrowserPackage: 'com.example.default',
            browserPackages: ['com.example.other', 'com.example.default'],
            servicePackages: [],
        })
        await openInAppBrowser(URL)
        expect(WebBrowser.openBrowserAsync).toHaveBeenCalledWith(URL, { browserPackage: 'com.example.default' })
    })

    it('rejects on Android when no browser supports Custom Tabs', async () => {
        Platform.OS = 'android'
        jest.mocked(WebBrowser.getCustomTabsSupportingBrowsersAsync).mockResolvedValue({
            browserPackages: [],
            servicePackages: [],
        })
        await expect(openInAppBrowser(URL)).rejects.toThrow()
        expect(WebBrowser.openBrowserAsync).not.toHaveBeenCalled()
    })

    it('does not wait for the user to close the browser on iOS', async () => {
        Platform.OS = 'ios'
        jest.mocked(WebBrowser.openBrowserAsync).mockReturnValue(new Promise(() => undefined))
        await expect(openInAppBrowser(URL)).resolves.toBeUndefined()
        expect(WebBrowser.getCustomTabsSupportingBrowsersAsync).not.toHaveBeenCalled()
    })
})
