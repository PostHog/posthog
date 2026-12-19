import { PlatformSupportSummary, SdkSupportDetails } from './platformSupportDetails'
import { SUPPORT_STATUS_ICONS } from './supportStatusIcons'

function SdkSupportLine({
    label,
    details: { status, supportedSinceVersion, note },
}: {
    label: string
    details: SdkSupportDetails
}): JSX.Element {
    const versionText = supportedSinceVersion
        ? `since ${supportedSinceVersion}`
        : status === 'unsupported'
          ? 'Not supported'
          : null

    return (
        <div className="flex items-start gap-2">
            <span className="flex h-4 w-4 shrink-0 items-center justify-center text-sm">
                {SUPPORT_STATUS_ICONS[status]}
            </span>
            <div className="flex min-w-0 flex-col">
                <div className="flex flex-wrap items-baseline gap-x-1.5">
                    <span className="font-semibold">{label}</span>
                    {versionText && <span className="opacity-75">{versionText}</span>}
                </div>
                {note && <div className="font-normal opacity-75">{note}</div>}
            </div>
        </div>
    )
}

export function PlatformSupportTooltipContent({
    label,
    summary: { native, hybridSdks },
}: {
    label: string
    summary: PlatformSupportSummary
}): JSX.Element {
    return (
        <div className="flex max-w-xs flex-col gap-1.5 py-0.5 text-left text-xs">
            <SdkSupportLine label={label} details={native} />
            {hybridSdks.length > 0 && (
                <div className="flex flex-col gap-1.5 pl-6">
                    {hybridSdks.map(({ key, label: hybridLabel, ...details }) => (
                        <SdkSupportLine key={key} label={hybridLabel} details={details} />
                    ))}
                </div>
            )}
        </div>
    )
}
