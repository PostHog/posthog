import { Link } from '@posthog/lemon-ui'

import { Feature, HybridSdkSupport, PlatformSupportConfig, SdkSupport } from './types'

const VIA_CODE_CONFIG = 'via code config'

const REACT_NATIVE_EXCEPTION_AUTOCAPTURE: SdkSupport = {
    version: '4.35.0',
    note: (
        <>
            <Link to="https://posthog.com/docs/error-tracking/installation/react-native#set-up-exception-autocapture">
                Exception autocapture is supported on React Native
            </Link>{' '}
            and can be controlled remotely using this toggle when running SDK version 4.35.0 or higher.
        </>
    ),
}

const FLUTTER_EXCEPTION_AUTOCAPTURE: SdkSupport = {
    version: '5.9.0',
    note: (
        <>
            <Link to="https://posthog.com/docs/error-tracking/installation/flutter#set-up-exception-autocapture">
                Exception autocapture is supported on Flutter
            </Link>{' '}
            and is enabled in your SDK config. This toggle doesn't control Dart errors, but it can turn off native crash
            capture.
        </>
    ),
}

const KMP_EXCEPTION_AUTOCAPTURE: SdkSupport = {
    version: '0.4.0',
    note: 'Enabled in your SDK config. This toggle can turn it off on iOS and Android.',
}

const REACT_NATIVE_MASKING: SdkSupport = {
    version: '4.88.4',
    note: (
        <>
            Requires <code>@posthog/react-native-plugin</code> 3.0.0 or later
        </>
    ),
}

const FLUTTER_MASKING: SdkSupport = { version: '6.3.0' }
const KMP_MASKING: SdkSupport = { version: '1.2.0' }
const REACT_NATIVE_AUTOCAPTURE: SdkSupport = { note: VIA_CODE_CONFIG }
const REACT_NATIVE_SURVEYS: SdkSupport = { version: '3.12.0' }

const REACT_NATIVE_LOG_CAPTURE: SdkSupport = {
    version: '4.35.0',
    note: (
        <>
            <Link to="https://posthog.com/docs/session-replay/console-log-recording?tab=React+Native">
                Console log recording is supported on React Native
            </Link>{' '}
            and can be controlled remotely using this toggle when running SDK version 4.35.0 or higher.
        </>
    ),
}

const REACT_NATIVE_LOG_CAPTURE_IOS: SdkSupport = {
    version: '4.35.0',
    note: (
        <>
            <Link to="https://posthog.com/docs/session-replay/console-log-recording?tab=React+Native">
                Console log recording is supported on React Native
            </Link>{' '}
            and can be controlled remotely using this toggle when running SDK version 4.35.0 or higher. On iOS it
            requires <code>posthog-react-native-session-replay</code> 1.4.1 or later.
        </>
    ),
}

const REACT_NATIVE_CAPTURE_REQUESTS: SdkSupport = {
    version: '4.35.0',
    note: (
        <>
            <Link to="https://posthog.com/docs/session-replay/network-recording?tab=React+Native">
                Network recording is supported on iOS only
            </Link>{' '}
            and can be controlled remotely using this toggle when running SDK version 4.35.0 or higher.
        </>
    ),
}

const EXCEPTION_AUTOCAPTURE_HYBRID_SDKS: HybridSdkSupport = {
    reactNative: REACT_NATIVE_EXCEPTION_AUTOCAPTURE,
    flutter: FLUTTER_EXCEPTION_AUTOCAPTURE,
    kmp: KMP_EXCEPTION_AUTOCAPTURE,
}
const MASKING_HYBRID_SDKS: HybridSdkSupport = {
    reactNative: REACT_NATIVE_MASKING,
    flutter: FLUTTER_MASKING,
    kmp: KMP_MASKING,
}
const AUTOCAPTURE_HYBRID_SDKS: HybridSdkSupport = { reactNative: REACT_NATIVE_AUTOCAPTURE }

export const FEATURE_SUPPORT: Record<Feature, PlatformSupportConfig> = {
    errorTrackingExceptionAutocapture: {
        web: {
            version: '1.63.2',
            note: 'Not supported by the js-lite package',
            hybridSdks: { flutter: { version: '5.12.0', note: VIA_CODE_CONFIG } },
        },
        ios: {
            version: '3.50.0',
            note: (
                <>
                    <Link to="https://posthog.com/docs/error-tracking/installation/ios#set-up-exception-autocapture">
                        Exception autocapture is supported on iOS
                    </Link>{' '}
                    and can be controlled remotely using this toggle when running SDK version 3.50.0 or higher. To
                    capture crashes on the first app launch, also enable it in your SDK config.
                </>
            ),
            hybridSdks: EXCEPTION_AUTOCAPTURE_HYBRID_SDKS,
        },
        android: {
            version: '3.32.0',
            note: (
                <>
                    <Link to="https://posthog.com/docs/error-tracking/installation/android#set-up-exception-autocapture">
                        Exception autocapture is supported on Android
                    </Link>{' '}
                    and can be controlled remotely using this toggle when running SDK version 3.32.0 or higher.
                </>
            ),
            hybridSdks: EXCEPTION_AUTOCAPTURE_HYBRID_SDKS,
        },
    },
    sessionReplayLogCapture: {
        web: { version: '1.31.1', note: 'Controlled by this toggle from version 1.31.1' },
        ios: {
            version: '3.41.0',
            note: (
                <>
                    <Link to="https://posthog.com/docs/session-replay/console-log-recording?tab=iOS">
                        Console log recording is supported on iOS
                    </Link>{' '}
                    and can be controlled remotely using this toggle when running SDK version 3.41.0 or higher.
                </>
            ),
            hybridSdks: { reactNative: REACT_NATIVE_LOG_CAPTURE_IOS, flutter: false },
        },
        android: {
            version: '3.32.0',
            note: (
                <>
                    <Link to="https://posthog.com/docs/session-replay/console-log-recording?tab=Android">
                        Console log recording is supported on Android
                    </Link>{' '}
                    and can be controlled remotely using this toggle when running SDK version 3.32.0 or higher.
                </>
            ),
            hybridSdks: { reactNative: REACT_NATIVE_LOG_CAPTURE, flutter: false },
        },
    },
    sessionReplayCanvasCapture: {
        web: {
            version: '1.101.0',
            hybridSdks: {
                flutter: {
                    note: (
                        <>
                            If you're using the <code>canvaskit</code> renderer on Flutter Web, you must also enable
                            canvas capture
                        </>
                    ),
                },
            },
        },
    },
    sessionReplayCaptureRequests: {
        web: { version: '1.39.0' },
        ios: {
            version: '3.41.1',
            note: (
                <>
                    <Link to="https://posthog.com/docs/session-replay/network-recording?tab=iOS">
                        Network recording is supported on iOS
                    </Link>{' '}
                    and can be controlled remotely using this toggle when running SDK version 3.41.1 or higher.
                </>
            ),
            hybridSdks: { reactNative: REACT_NATIVE_CAPTURE_REQUESTS, flutter: false },
        },
        android: {
            version: '3.32.0',
            note: (
                <>
                    <Link to="https://posthog.com/docs/session-replay/network-recording?tab=Android">
                        Network recording is supported on Android
                    </Link>{' '}
                    and can be controlled remotely using this toggle when running SDK version 3.32.0 or higher. Your app
                    must add <code>PostHogOkHttpInterceptor</code> to its OkHttp client.
                </>
            ),
            hybridSdks: { reactNative: false, flutter: false },
        },
    },
    sessionReplayCaptureHeadersAndPayloads: {
        web: { version: '1.104.4' },
    },
    sessionReplayAuthorizedDomains: {
        web: { version: '1.5.0' },
    },
    sessionReplayMasking: {
        web: { version: '1.231.0' },
        ios: {
            version: '4.2.0',
            hybridSdks: MASKING_HYBRID_SDKS,
        },
        android: {
            version: '4.2.0',
            hybridSdks: MASKING_HYBRID_SDKS,
        },
    },
    autocapture: {
        web: { version: '1.50.9', note: 'Controlled by this toggle from version 1.50.9' },
        ios: {
            version: '3.24.0',
            note: VIA_CODE_CONFIG,
            hybridSdks: AUTOCAPTURE_HYBRID_SDKS,
        },
        android: {
            version: '3.68.0',
            note: VIA_CODE_CONFIG,
            hybridSdks: AUTOCAPTURE_HYBRID_SDKS,
        },
    },
    heatmaps: {
        web: { version: '1.129.0' },
    },
    deadClicks: {
        web: { version: '1.179.0' },
        android: { version: '3.68.0', note: VIA_CODE_CONFIG },
    },
    webVitals: {
        web: { version: '1.141.2' },
    },
    surveys: {
        web: { version: '1.81.1' },
        ios: {
            version: '3.31.0',
            note: 'Enabled by default',
            hybridSdks: {
                reactNative: REACT_NATIVE_SURVEYS,
                flutter: { version: '5.1.0' },
                kmp: { version: '0.11.0' },
            },
        },
        android: {
            version: '3.21.0',
            note: (
                <>
                    Needs your own survey UI, or the <code>posthog-android-surveys-compose</code> module (3.49.0+)
                </>
            ),
            hybridSdks: {
                reactNative: REACT_NATIVE_SURVEYS,
                flutter: { version: '5.4.0' },
                kmp: {
                    version: '0.11.0',
                    note: (
                        <>
                            Requires the <code>posthog-android-surveys-compose</code> module
                        </>
                    ),
                },
            },
        },
    },
    logsCapture: {
        web: { version: '1.319.0' },
    },
}
