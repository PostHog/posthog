import { Region } from '~/types'

import { canLogInAsFromCurrentOrigin, getAdminUrl, getUserAdminUrl, getUserLogInAsUrl } from './userAdmin'

const US_ADMIN = 'https://admin-us.example.com'
const EU_ADMIN = 'https://admin-eu.example.com'
const ADMIN_PORTAL_URLS = { [Region.US]: US_ADMIN, [Region.EU]: EU_ADMIN }

const ADMIN_URL_CASES: [Region.US | Region.EU, string, Partial<Record<Region, string>>, string, boolean][] = [
    [Region.US, 'https://us.posthog.com', {}, 'https://us.posthog.com', true],
    [Region.EU, 'https://us.posthog.com', {}, 'https://eu.posthog.com', false],
    [Region.US, 'https://eu.posthog.com', {}, 'https://us.posthog.com', false],
    [Region.EU, 'https://eu.posthog.com', {}, 'https://eu.posthog.com', true],
    [Region.US, 'https://app.posthog.com', {}, 'https://us.posthog.com', true],
    [Region.EU, 'https://app.posthog.com', {}, 'https://eu.posthog.com', false],
    [Region.US, 'http://localhost:8011', {}, 'http://localhost:8011', true],
    [Region.EU, 'https://app.dev.posthog.dev', {}, 'https://app.dev.posthog.dev', true],
    [Region.US, 'https://us.posthog.com', ADMIN_PORTAL_URLS, US_ADMIN, false],
    [Region.US, US_ADMIN, ADMIN_PORTAL_URLS, US_ADMIN, true],
    [Region.EU, US_ADMIN, ADMIN_PORTAL_URLS, EU_ADMIN, false],
]

describe('userAdmin', () => {
    test.each(ADMIN_URL_CASES)(
        'opens %s users from %s with portal urls %j in %s admin',
        (region, currentOrigin, adminPortalUrls, expectedAdminOrigin, canLogInAs) => {
            expect(getUserAdminUrl(region, 42, currentOrigin, adminPortalUrls)).toBe(
                `${expectedAdminOrigin}/admin/posthog/user/42/change/`
            )
            expect(getUserLogInAsUrl(region, 42, currentOrigin, adminPortalUrls)).toBe(
                `${expectedAdminOrigin}/admin/console/users/42/log-in-as/log-in/`
            )
            expect(canLogInAsFromCurrentOrigin(region, currentOrigin, adminPortalUrls)).toBe(canLogInAs)
        }
    )

    test.each([
        [Region.US, ADMIN_PORTAL_URLS, `${US_ADMIN}/admin/`],
        [Region.EU, { [Region.US]: US_ADMIN }, '/admin/'],
        [null, ADMIN_PORTAL_URLS, '/admin/'],
    ])('links %s staff with portal urls %j to %s', (region, adminPortalUrls, expectedUrl) => {
        expect(getAdminUrl('/admin/', region, adminPortalUrls)).toBe(expectedUrl)
    })
})
