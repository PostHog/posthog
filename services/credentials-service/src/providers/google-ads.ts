import { ACCESS_TOKEN_ONLY, OAUTH_REFRESH } from './defaults'
import { GOOGLE_AUTHORIZE, GOOGLE_TOKEN, GOOGLE_TOKEN_INFO, GOOGLE_USERINFO_EMAIL_SCOPE } from './google'
import type { ProviderSpec } from './schema'

export const googleAds: ProviderSpec = {
    kind: 'google-ads',
    label: 'Google Ads',
    authTypes: { default: 'oauth', others: [] },
    authorize: {
        ...GOOGLE_AUTHORIZE,
        // `select_account` always shows the account chooser, so a user whose signed-in account can't reach the
        // customer ID can reconnect with the one that can.
        extraParams: [
            ['access_type', 'offline'],
            ['prompt', 'consent select_account'],
        ],
        scope: `https://www.googleapis.com/auth/adwords ${GOOGLE_USERINFO_EMAIL_SCOPE}`,
    },
    token: GOOGLE_TOKEN,
    clientSecretKeys: {
        clientId: '__PROVIDER_GOOGLE_ADS_APP_CLIENT_ID',
        clientSecret: '__PROVIDER_GOOGLE_ADS_APP_CLIENT_SECRET',
    },
    identityConfigKeys: ['sub', 'email'],
    tokenInfo: GOOGLE_TOKEN_INFO,
    refresh: { ...OAUTH_REFRESH, mode: 'static' },
    resolveExposes: ACCESS_TOKEN_ONLY,
    displayName: { configPaths: ['email'] },
}
