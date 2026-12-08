import { ReactNode } from 'react'

export type Feature =
    | 'errorTrackingExceptionAutocapture'
    | 'sessionReplayLogCapture'
    | 'sessionReplayCanvasCapture'
    | 'sessionReplayCaptureRequests'
    | 'sessionReplayCaptureHeadersAndPayloads'
    | 'sessionReplayAuthorizedDomains'
    | 'sessionReplayMasking'
    | 'autocapture'
    | 'heatmaps'
    | 'deadClicks'
    | 'webVitals'
    | 'surveys'
    | 'logsCapture'

export type Platform = 'web' | 'ios' | 'android'
export type HybridSdk = 'reactNative' | 'flutter' | 'kmp'

type SdkSupportConfig = { note?: ReactNode; version?: string }

export type SdkSupport = false | SdkSupportConfig

export type HybridSdkSupport = Partial<Record<HybridSdk, SdkSupport>>

/** `version` and `note` describe the platform's native SDK; `hybridSdks` are the SDKs that wrap it. */
export type PlatformSupport = false | (SdkSupportConfig & { hybridSdks?: HybridSdkSupport })

export type PlatformSupportConfig = Partial<Record<Platform, PlatformSupport>>

export type SupportStatus = 'supported' | 'caveat' | 'unsupported'
