import * as WebBrowser from 'expo-web-browser'
import { Platform } from 'react-native'

import { openInBrowserApp } from '../../modules/system-browser'
import { openInBrowser } from './browser'

jest.mock('expo-web-browser', () => ({
    openBrowserAsync: jest.fn().mockResolvedValue({ type: 'opened' }),
}))
jest.mock('../../modules/system-browser', () => ({ openInBrowserApp: jest.fn().mockResolvedValue(undefined) }))

const URL = 'https://us.posthog.com/project/2/inbox/reports/abc-123'

describe('openInBrowser', () => {
    const os = Platform.OS
    beforeEach(() => {
        jest.clearAllMocks()
    })
    afterEach(() => {
        Platform.OS = os
    })

    it('opens the browser app on Android, because a Custom Tab hands a verified app link back to this app', async () => {
        Platform.OS = 'android'
        await openInBrowser(URL)
        expect(openInBrowserApp).toHaveBeenCalledWith(URL)
        expect(WebBrowser.openBrowserAsync).not.toHaveBeenCalled()
    })

    it('rejects on Android when no browser can open the link, so the caller can fall back', async () => {
        Platform.OS = 'android'
        jest.mocked(openInBrowserApp).mockRejectedValueOnce(new Error('No Activity found to handle Intent'))
        await expect(openInBrowser(URL)).rejects.toThrow()
    })

    it('does not wait for the user to close the in-app browser on iOS', async () => {
        Platform.OS = 'ios'
        jest.mocked(WebBrowser.openBrowserAsync).mockReturnValue(new Promise(() => undefined))
        await expect(openInBrowser(URL)).resolves.toBeUndefined()
        expect(openInBrowserApp).not.toHaveBeenCalled()
    })
})
