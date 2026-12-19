/** Minimum posthog-js version that understands V2 trigger groups. Older web SDKs fall back to legacy conditions. */
export const TRIGGER_GROUPS_MIN_SDK_VERSION = '1.369.0'

/** Minimum mobile SDK versions that understand trigger groups. Older mobile SDKs use the legacy settings. */
export const TRIGGER_GROUPS_MIN_MOBILE_SDK_VERSIONS = {
    ios: '4.1.0',
    android: '4.1.0',
    reactNative: '4.89.0',
    flutter: '6.1.0',
    // posthog-react-native skips a group's minimum duration when the native plugin lacks setSessionReplayMinimumDuration.
    reactNativePlugin: '3.0.0',
} as const

export const REACT_NATIVE_PLUGIN_MIGRATION_GUIDE_URL =
    'https://github.com/PostHog/posthog-js/blob/main/packages/react-native-plugin/MIGRATION.md'
