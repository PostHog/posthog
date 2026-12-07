import { ReactNode } from 'react'

import { isObject } from 'lib/utils/guards'

import { HybridSdk, Platform, PlatformSupport, SdkSupport, SupportStatus } from './types'

export const PLATFORM_LABELS: Record<Platform, string> = {
    web: 'Web',
    ios: 'iOS',
    android: 'Android',
}

const HYBRID_SDK_LABELS: Record<HybridSdk, string> = {
    reactNative: 'React Native',
    flutter: 'Flutter',
    kmp: 'KMP',
}

export type SdkSupportDetails = {
    status: SupportStatus
    supportedSinceVersion: string | false
    note: ReactNode | undefined
}

function sdkSupportDetails(sdk: SdkSupport | undefined): SdkSupportDetails {
    if (!isObject(sdk)) {
        return { status: 'unsupported', supportedSinceVersion: false, note: undefined }
    }
    const supportedSinceVersion = sdk.version || false
    const status: SupportStatus = sdk.note ? 'caveat' : supportedSinceVersion ? 'supported' : 'unsupported'
    return { status, supportedSinceVersion, note: sdk.note }
}

export type PlatformSupportSummary = {
    status: SupportStatus
    hasSupportedSdk: boolean
    hasDetails: boolean
    native: SdkSupportDetails
    hybridSdks: Array<{ key: HybridSdk; label: string } & SdkSupportDetails>
}

export function platformSupportSummary(platform: PlatformSupport | undefined): PlatformSupportSummary {
    const native = sdkSupportDetails(platform)
    const hybridConfig = isObject(platform) ? platform.hybridSdks : undefined
    const hybridSdks = (Object.entries(hybridConfig ?? {}) as [HybridSdk, SdkSupport][]).map(([key, sdk]) => ({
        key,
        label: HYBRID_SDK_LABELS[key],
        ...sdkSupportDetails(sdk),
    }))

    const sdks = [native, ...hybridSdks]
    const statuses = new Set(sdks.map((sdk) => sdk.status))
    const status: SupportStatus = statuses.size === 1 ? native.status : 'caveat'

    return {
        status,
        hasSupportedSdk: sdks.some((sdk) => sdk.supportedSinceVersion !== false),
        hasDetails: !!native.supportedSinceVersion || !!native.note || hybridSdks.length > 0,
        native,
        hybridSdks,
    }
}
